import os
import time
import io
import csv
import json
import re
import hmac
import hashlib
import threading
import urllib.parse
from functools import wraps
from datetime import datetime, timezone, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests
from requests.adapters import HTTPAdapter
import pyotp
from flask import Flask, render_template_string, request, Response, jsonify, session, redirect

app = Flask(__name__)

# --- ENVIRONMENT CONFIGURATION ---
CLIENT_ID = os.getenv("UPSTOX_CLIENT_ID")
CLIENT_SECRET = os.getenv("UPSTOX_CLIENT_SECRET")
REDIRECT_URI = os.getenv("UPSTOX_REDIRECT_URI", "http://127.0.0.1:5000/")
USER_ID = os.getenv("UPSTOX_USER_ID")
PIN = os.getenv("UPSTOX_PIN")
TOTP_KEY = os.getenv("UPSTOX_TOTP_KEY")
ENV_ACCESS_TOKEN = os.getenv("UPSTOX_ACCESS_TOKEN")
SPREADSHEET_ID = os.getenv("SPREADSHEET_ID", "1fpXdodshvwHcduwffOhEK54K-a7a4TmOZF2Q-EgVRzM")

# Render.com Environment Variable for /positions page password
POSITION_PAGE_PASSWORD = (
    os.getenv("POSITION_PAGE_PASSWORD")
    or os.getenv("POSITOIN_PAGE_PASSWORD")
    or ""
).strip()

# Deterministic secret key so sessions stay valid across Gunicorn workers on Render
_SECRET_SEED = (
    os.getenv("FLASK_SECRET_KEY")
    or f"upstox-positions-auth-{POSITION_PAGE_PASSWORD}-{CLIENT_SECRET or 'default-key'}"
)
app.secret_key = hashlib.sha256(_SECRET_SEED.encode("utf-8")).hexdigest()
app.permanent_session_lifetime = timedelta(hours=12)

SESSION_FILE_PATH = os.getenv("UPSTOX_SESSION_FILE", "/tmp/upstox_session.json")
AUTO_ORDER_STATE_PATH = "/tmp/upstox_auto_order_state.json"
DYNAMIC_TSL_STATE_PATH = "/tmp/upstox_dynamic_tsl_state.json"

AUTH_THREAD_LOCK = threading.Lock()
ORDER_EXECUTION_LOCK = threading.Lock()
CACHE_LOCK = threading.Lock()
WATCHDOG_STOP_EVENT = threading.Event()
WATCHDOG_THREAD = None

IST = timezone(timedelta(hours=5, minutes=30))
DUPLICATE_COOLDOWN_SECONDS = 450
TRAILING_SL_PERCENT = 5.0

INSTRUMENT_KEYS = {
    "NIFTY": "NSE_INDEX|Nifty 50",
    "BANKNIFTY": "NSE_INDEX|Nifty Bank"
}

OPEN_ORDER_STATUSES = {
    "open", "pending", "trigger pending", "open pending",
    "validation pending", "modify pending", "modify validation pending",
    "after market order req received", "put order req received",
    "scheduled", "active"
}

FAILED_ORDER_STATUSES = {
    "rejected", "cancelled", "canceled", "expired", "failed"
}

AUTH_COOLDOWN = {
    "last_failure_time": 0.0,
    "cooldown_duration": 300,       # 5 min default; escalates up to 3600s on lockout/429
    "consecutive_failures": 0,
    "last_error": None,
    "last_success_time": 0.0,
    "last_manual_click_time": 0.0,
    "stuck_detections": 0,
    "auto_recoveries": 0,
    "status": "IDLE",               # IDLE | AUTHENTICATED | COOLDOWN | ERROR
}

# --- PERSISTENT HTTP CONNECTION POOL ---
HTTP_SESSION = requests.Session()
_http_adapter = HTTPAdapter(pool_connections=30, pool_maxsize=30, max_retries=0)
HTTP_SESSION.mount("https://", _http_adapter)
HTTP_SESSION.mount("http://", _http_adapter)

# --- IN-MEMORY STALE-WHILE-REVALIDATE (SWR) CACHES ---
EXPIRY_CACHE = {}                 # symbol -> {"ts": float, "expiries": list}
CHAIN_CACHE = {}                  # (instrument_key, expiry) -> {"ts": float, "data": list}
CHAIN_REFRESH_INFLIGHT = set()
DASHBOARD_CFG_CACHE = {"ts": 0.0, "cfg": None, "latency_ms": 0}
HISTORY_CACHE = {}                # sheet_key -> {"ts": float, "snapshots": list}
HISTORY_REFRESH_INFLIGHT = set()
LAST_DIAGNOSTICS = {
    "upstox_ms": 0,
    "gsheet_ms": 0,
    "total_cycle_ms": 0,
    "gsheet_status": "OK",
    "upstox_status": "OK",
    "updated_at": "-"
}


# --- POSITIONS PAGE AUTH HELPERS ---
def is_positions_authenticated():
    if not POSITION_PAGE_PASSWORD:
        return False
    return bool(session.get("positions_authenticated") is True)


def require_positions_auth(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not is_positions_authenticated():
            return jsonify({
                "success": False,
                "error": "Unauthorized. Please unlock /positions with your password first.",
                "message": "Unauthorized. Please unlock /positions first."
            }), 401
        return fn(*args, **kwargs)
    return wrapper


def get_upstox_proxies():
    proxy_url = (
        os.getenv("STATIC_IP_PROXY_URL")
        or os.getenv("QUOTAGUARDSHIELD_URL")
        or os.getenv("HTTPS_PROXY")
        or os.getenv("HTTP_PROXY")
    )
    if proxy_url and proxy_url.strip():
        clean = proxy_url.strip()
        return {"http": clean, "https": clean}
    return None


# --- SESSION MANAGEMENT & AUTOMATED STUCK RECOVERY ---
def next_330am_ist_timestamp(from_ts: float) -> float:
    dt_ist = datetime.fromtimestamp(from_ts, tz=IST)
    cutoff = dt_ist.replace(hour=3, minute=30, second=0, microsecond=0)
    if dt_ist >= cutoff:
        cutoff = cutoff + timedelta(days=1)
    return cutoff.timestamp()


def load_session_token():
    try:
        if os.path.exists(SESSION_FILE_PATH):
            with open(SESSION_FILE_PATH, "r") as f:
                data = json.load(f)
            token = (data.get("access_token") or "").strip()
            gen_at = float(data.get("generated_at", 0) or 0)
            if token and gen_at > 0 and time.time() < next_330am_ist_timestamp(gen_at):
                return token
    except Exception as e:
        AUTH_COOLDOWN["last_error"] = f"Session read error: {e}"
    if ENV_ACCESS_TOKEN and ENV_ACCESS_TOKEN.strip():
        return ENV_ACCESS_TOKEN.strip()
    return None


def save_session_token(token):
    try:
        os.makedirs(os.path.dirname(SESSION_FILE_PATH) or ".", exist_ok=True)
        with open(SESSION_FILE_PATH, "w") as f:
            json.dump(
                {
                    "access_token": token,
                    "generated_at": time.time(),
                    "generated_ist": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST"),
                },
                f,
            )
    except Exception as e:
        AUTH_COOLDOWN["last_error"] = f"Session write error: {e}"


def invalidate_session():
    if os.path.exists(SESSION_FILE_PATH):
        try:
            os.remove(SESSION_FILE_PATH)
        except Exception:
            pass


def cooldown_remaining_seconds() -> int:
    last_fail = float(AUTH_COOLDOWN.get("last_failure_time") or 0.0)
    cd = float(AUTH_COOLDOWN.get("cooldown_duration") or 300)
    if last_fail <= 0:
        return 0
    return max(0, int(cd - (time.time() - last_fail)))


def perform_single_auth(force_refresh=False, manual_trigger=False):
    with AUTH_THREAD_LOCK:
        now = time.time()

        if manual_trigger:
            if now - AUTH_COOLDOWN["last_manual_click_time"] < 5:
                AUTH_COOLDOWN["last_error"] = "Please wait 5 seconds before clicking Manual Authenticate again."
                return None
            AUTH_COOLDOWN["last_manual_click_time"] = now
        else:
            if not force_refresh:
                existing = load_session_token()
                if existing:
                    AUTH_COOLDOWN["status"] = "AUTHENTICATED"
                    return existing

            rem = cooldown_remaining_seconds()
            if rem > 0:
                AUTH_COOLDOWN["status"] = "COOLDOWN"
                app.logger.warning(f"Upstox auth in cooldown ({rem}s remaining); skipping login.")
                return None

        if not all([CLIENT_ID, USER_ID, PIN, TOTP_KEY]):
            if ENV_ACCESS_TOKEN and ENV_ACCESS_TOKEN.strip():
                AUTH_COOLDOWN["status"] = "AUTHENTICATED"
                return ENV_ACCESS_TOKEN.strip()
            msg = "Missing TOTP credentials (UPSTOX_CLIENT_ID, UPSTOX_USER_ID, UPSTOX_PIN, UPSTOX_TOTP_KEY)."
            AUTH_COOLDOWN["last_error"] = msg
            AUTH_COOLDOWN["status"] = "ERROR"
            app.logger.error(msg)
            return None

        try:
            clean_totp = str(TOTP_KEY).strip().upper().replace(" ", "").replace("-", "")
            totp_code = str(pyotp.TOTP(clean_totp).now()).zfill(6)
            res = HTTP_SESSION.post(
                "https://api.upstox.com/v2/totp-login/authorization/token",
                json={"totp": totp_code, "pin": str(PIN).strip()},
                headers={
                    "accept": "application/json",
                    "Content-Type": "application/json",
                    "x-api-key": str(CLIENT_ID).strip(),
                },
                proxies=get_upstox_proxies(),
                timeout=10,
            )
            body = res.json() if res.content else {}
            if res.status_code == 200:
                token = body.get("access_token") or (body.get("data") or {}).get("access_token")
                if token:
                    save_session_token(token)
                    AUTH_COOLDOWN["last_failure_time"] = 0.0
                    AUTH_COOLDOWN["cooldown_duration"] = 300
                    AUTH_COOLDOWN["consecutive_failures"] = 0
                    AUTH_COOLDOWN["last_error"] = None
                    AUTH_COOLDOWN["last_success_time"] = time.time()
                    AUTH_COOLDOWN["status"] = "AUTHENTICATED"
                    if not manual_trigger and force_refresh:
                        AUTH_COOLDOWN["auto_recoveries"] += 1
                    app.logger.info("Upstox TOTP token generated and cached.")
                    return token

            err_msg = (
                body.get("message")
                or ((body.get("errors") or [{}])[0].get("message") if isinstance(body.get("errors"), list) else None)
                or res.text
                or f"HTTP {res.status_code}"
            )
            full_err = f"HTTP {res.status_code}: {err_msg}"
            AUTH_COOLDOWN["last_failure_time"] = time.time()
            AUTH_COOLDOWN["consecutive_failures"] += 1
            AUTH_COOLDOWN["last_error"] = full_err
            AUTH_COOLDOWN["status"] = "ERROR"

            lower_err = str(full_err).lower()
            if res.status_code in (429, 403) or any(k in lower_err for k in ("lockout", "paused", "rate", "too many")):
                AUTH_COOLDOWN["cooldown_duration"] = min(3600, max(1800, AUTH_COOLDOWN["cooldown_duration"] * 2))
            else:
                AUTH_COOLDOWN["cooldown_duration"] = min(1800, 300 * AUTH_COOLDOWN["consecutive_failures"])

            app.logger.error(f"Upstox TOTP auth failed: {full_err}")
        except Exception as e:
            full_err = f"Auth exception: {e}"
            AUTH_COOLDOWN["last_failure_time"] = time.time()
            AUTH_COOLDOWN["consecutive_failures"] += 1
            AUTH_COOLDOWN["last_error"] = full_err
            AUTH_COOLDOWN["status"] = "ERROR"
            AUTH_COOLDOWN["cooldown_duration"] = min(1800, 300 * AUTH_COOLDOWN["consecutive_failures"])
            app.logger.error(full_err)

        return None


def get_valid_token(auto_recover=True):
    token = load_session_token()
    if token:
        AUTH_COOLDOWN["status"] = "AUTHENTICATED"
        return token
    if auto_recover:
        return perform_single_auth(force_refresh=True, manual_trigger=False)
    return None


def report_token_stuck(reason="Token expired or rejected by Upstox"):
    AUTH_COOLDOWN["stuck_detections"] += 1
    AUTH_COOLDOWN["last_error"] = reason
    invalidate_session()
    if cooldown_remaining_seconds() == 0:
        perform_single_auth(force_refresh=True, manual_trigger=False)


def _auth_watchdog_loop(interval_sec=60):
    while not WATCHDOG_STOP_EVENT.is_set():
        try:
            token = load_session_token()
            if not token and cooldown_remaining_seconds() == 0:
                perform_single_auth(force_refresh=True, manual_trigger=False)
        except Exception:
            pass
        WATCHDOG_STOP_EVENT.wait(interval_sec)


def start_auth_watchdog(interval_sec=60):
    global WATCHDOG_THREAD
    if WATCHDOG_THREAD and WATCHDOG_THREAD.is_alive():
        return
    WATCHDOG_STOP_EVENT.clear()
    WATCHDOG_THREAD = threading.Thread(
        target=_auth_watchdog_loop,
        args=(interval_sec,),
        name="upstox-auth-watchdog",
        daemon=True,
    )
    WATCHDOG_THREAD.start()


# --- STATIC IP CHECK & REGISTRATION ---
def get_current_outbound_ip():
    proxies = get_upstox_proxies()
    for url in ("https://api.ipify.org?format=json", "https://ifconfig.me/ip"):
        try:
            res = HTTP_SESSION.get(url, proxies=proxies, timeout=5)
            if res.status_code == 200:
                return res.json().get("ip", "").strip() if "ipify" in url else res.text.strip()
        except Exception:
            continue
    return ""


def fetch_upstox_static_ip_status():
    outbound_ip = get_current_outbound_ip()
    token = get_valid_token()
    if not token:
        return {"outbound_ip": outbound_ip, "primary_ip": None, "secondary_ip": None, "is_matched": False, "error": "Upstox access token unavailable."}
    try:
        res = HTTP_SESSION.get(
            "https://api.upstox.com/v2/user/ip",
            headers={"Accept": "application/json", "Content-Type": "application/json", "Authorization": f"Bearer {token}"},
            proxies=get_upstox_proxies(),
            timeout=6
        )
        if res.status_code == 401:
            report_token_stuck("401 on /user/ip")
        if res.status_code == 200:
            data = res.json().get("data", {}) or {}
            p_ip, s_ip = data.get("primary_ip") or "", data.get("secondary_ip") or ""
            return {"outbound_ip": outbound_ip, "primary_ip": p_ip, "secondary_ip": s_ip, "is_matched": bool(outbound_ip and outbound_ip in (p_ip, s_ip)), "error": None}
        rj = res.json() if res.content else {}
        err = rj.get("errors", [{}])[0].get("message") if isinstance(rj.get("errors"), list) and rj.get("errors") else res.text
        return {"outbound_ip": outbound_ip, "primary_ip": None, "secondary_ip": None, "is_matched": False, "error": f"HTTP {res.status_code}: {err}"}
    except Exception as e:
        return {"outbound_ip": outbound_ip, "primary_ip": None, "secondary_ip": None, "is_matched": False, "error": str(e)}


def update_upstox_static_ip(primary_ip, secondary_ip=None):
    token = get_valid_token()
    if not token:
        return False, "Upstox access token unavailable."
    clean_p = str(primary_ip or "").strip()
    if not clean_p:
        return False, "Primary IP is required."
    payload = {"primary_ip": clean_p}
    clean_s = str(secondary_ip or "").strip()
    if clean_s and clean_s != clean_p:
        payload["secondary_ip"] = clean_s
    try:
        res = HTTP_SESSION.put(
            "https://api.upstox.com/v2/user/ip",
            json=payload,
            headers={"Accept": "application/json", "Content-Type": "application/json", "Authorization": f"Bearer {token}"},
            proxies=get_upstox_proxies(),
            timeout=8
        )
        rj = res.json() if res.content else {}
        if res.status_code == 200 and rj.get("status") == "success":
            return True, f"Static IP Registered ({clean_p})!"
        err = rj.get("errors", [{}])[0].get("message") if isinstance(rj.get("errors"), list) and rj.get("errors") else res.text
        return False, f"Static IP Update Rejected ({res.status_code}): {err}"
    except Exception as e:
        return False, f"Static IP Update Exception: {e}"


# --- TIME & PERSISTENT STATE HELPERS ---
def get_ist_now():
    return datetime.now(IST)


def get_ist_today_str():
    return get_ist_now().strftime("%Y-%m-%d")


def parse_upstox_order_timestamp(ts_str):
    if not ts_str:
        return 0.0
    s = str(ts_str).strip()
    try:
        iso_s = s.replace("Z", "+00:00")
        if "T" in iso_s:
            dt = datetime.fromisoformat(iso_s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=IST)
            return dt.timestamp()
    except Exception:
        pass
    s_clean = re.sub(r'\.\d+$', '', s)
    for fmt in (
        "%Y-%m-%d %H:%M:%S", "%d-%m-%Y %H:%M:%S", "%d/%m/%Y %H:%M:%S",
        "%m/%d/%Y %H:%M:%S", "%d-%b-%Y %H:%M:%S",
        "%Y-%m-%d %H:%M", "%d-%m-%Y %H:%M", "%d/%m/%Y %H:%M", "%d-%b-%Y %H:%M"
    ):
        try:
            return datetime.strptime(s_clean, fmt).replace(tzinfo=IST).timestamp()
        except ValueError:
            pass
    return 0.0


def format_duration_hm(seconds):
    sec = max(0, int(seconds))
    mins, rem_s = divmod(sec, 60)
    hrs, rem_m = divmod(mins, 60)
    if hrs > 0:
        return f"{hrs}h {rem_m}m"
    return f"{rem_m}m {rem_s}s"


def load_auto_order_state():
    today = get_ist_today_str()
    try:
        if os.path.exists(AUTO_ORDER_STATE_PATH):
            with open(AUTO_ORDER_STATE_PATH, "r") as f:
                data = json.load(f)
                if data.get("date") == today:
                    return data
    except Exception:
        pass
    return {"date": today, "recent_submissions": {}, "cancelled_signatures": [], "exit_cooldowns": {}}


def save_auto_order_state(state):
    try:
        with open(AUTO_ORDER_STATE_PATH, "w") as f:
            json.dump(state, f)
    except Exception:
        pass


def load_dynamic_tsl_state():
    today = get_ist_today_str()
    try:
        if os.path.exists(DYNAMIC_TSL_STATE_PATH):
            with open(DYNAMIC_TSL_STATE_PATH, "r") as f:
                data = json.load(f)
                if data.get("date") == today:
                    return data
    except Exception:
        pass
    return {"date": today, "contracts": {}, "by_token": {}}


def save_dynamic_tsl_state(state):
    try:
        with open(DYNAMIC_TSL_STATE_PATH, "w") as f:
            json.dump(state, f)
    except Exception:
        pass


def round_tick(price, tick=0.05):
    if price is None or price <= 0:
        return 0.05
    return round(round(price / tick) * tick, 2)


# --- DYNAMIC TRAILING SL & TARGET ENGINE ---
def compute_dynamic_sl_target(side, entry_price, current_ltp, prev_best_price, sl_percent, target_percent, prev_sl=None, prev_target=None, trail_percent=TRAILING_SL_PERCENT):
    side = str(side).upper()
    entry_price = float(entry_price)
    current_ltp = float(current_ltp) if current_ltp and current_ltp > 0 else entry_price
    if side == "BUY":
        if prev_best_price is None or prev_best_price <= 0:
            prev_best_price = entry_price
        best_price = max(entry_price, prev_best_price, current_ltp)
        fav = max(0.0, best_price - entry_price)
        new_sl = None
        if sl_percent is not None and sl_percent > 0:
            initial_sl = entry_price * (1.0 - sl_percent / 100.0)
            trail_step = entry_price * (trail_percent / 100.0)
            completed_steps = int((fav + 1e-9) // trail_step) if trail_step > 0 else 0
            cand = round_tick(initial_sl + completed_steps * trail_step)
            new_sl = max(float(prev_sl), cand) if prev_sl is not None else cand
        new_target = None
        if target_percent is not None and target_percent > 0:
            cand = round_tick(entry_price * (1.0 + target_percent / 100.0) + fav * (target_percent / 100.0))
            new_target = max(float(prev_target), cand) if prev_target is not None else cand
    else:
        if prev_best_price is None or prev_best_price <= 0:
            prev_best_price = entry_price
        best_price = min(entry_price, prev_best_price, current_ltp)
        fav = max(0.0, entry_price - best_price)
        new_sl = None
        if sl_percent is not None and sl_percent > 0:
            initial_sl = entry_price * (1.0 + sl_percent / 100.0)
            trail_step = entry_price * (trail_percent / 100.0)
            completed_steps = int((fav + 1e-9) // trail_step) if trail_step > 0 else 0
            cand = round_tick(initial_sl - completed_steps * trail_step)
            new_sl = min(float(prev_sl), cand) if prev_sl is not None else cand
        new_target = None
        if target_percent is not None and target_percent > 0:
            cand = round_tick(entry_price * (1.0 - target_percent / 100.0) - fav * (target_percent / 100.0))
            new_target = min(float(prev_target), cand) if prev_target is not None else cand
    return {"best_price": round(best_price, 2), "favorable_move": round(fav, 2), "new_sl": new_sl, "new_target": new_target}


def modify_upstox_gtt_sl_target(gtt_order, new_sl, new_target, new_entry=None, new_qty=None):
    token = get_valid_token()
    if not token:
        return False, "Upstox token unavailable."
    gtt_order_id = gtt_order.get("gtt_order_id")
    raw_rules = gtt_order.get("raw_rules") or []
    entry_rule = next((r for r in raw_rules if str(r.get("strategy", "")).upper() == "ENTRY"), None)
    if not gtt_order_id or not entry_rule:
        return False, "Missing GTT ID or ENTRY rule."
    entry_trigger = float(new_entry) if (new_entry is not None and float(new_entry) > 0) else float(entry_rule.get("trigger_price", 0.05))
    qty_val = int(new_qty) if (new_qty is not None and int(new_qty) > 0) else int(gtt_order.get("quantity", 1))
    updated_rules = [{"strategy": "ENTRY", "trigger_type": entry_rule.get("trigger_type", "IMMEDIATE"), "trigger_price": entry_trigger}]
    existing_tgt = next((r for r in raw_rules if str(r.get("strategy", "")).upper() == "TARGET"), None)
    if new_target is not None and float(new_target) > 0:
        updated_rules.append({"strategy": "TARGET", "trigger_type": "IMMEDIATE", "trigger_price": float(new_target)})
    elif existing_tgt and new_target is None:
        updated_rules.append({"strategy": "TARGET", "trigger_type": existing_tgt.get("trigger_type", "IMMEDIATE"), "trigger_price": float(existing_tgt.get("trigger_price", 0.05))})
    existing_sl = next((r for r in raw_rules if str(r.get("strategy", "")).upper() == "STOPLOSS"), None)
    if new_sl is not None and float(new_sl) > 0:
        updated_rules.append({"strategy": "STOPLOSS", "trigger_type": "IMMEDIATE", "trigger_price": float(new_sl)})
    elif existing_sl and new_sl is None:
        updated_rules.append({"strategy": "STOPLOSS", "trigger_type": existing_sl.get("trigger_type", "IMMEDIATE"), "trigger_price": float(existing_sl.get("trigger_price", 0.05))})
    try:
        res = HTTP_SESSION.put(
            "https://api.upstox.com/v3/order/gtt/modify",
            json={"type": gtt_order.get("type", "MULTIPLE"), "quantity": qty_val, "gtt_order_id": gtt_order_id, "rules": updated_rules},
            headers={"Accept": "application/json", "Content-Type": "application/json", "Authorization": f"Bearer {token}"},
            proxies=get_upstox_proxies(),
            timeout=8
        )
        if res.status_code == 401:
            report_token_stuck("401 on GTT modify")
        rj = res.json() if res.content else {}
        if res.status_code == 200 and rj.get("status") == "success":
            return True, f"Updated GTT {gtt_order_id} -> Qty: {qty_val} | Entry: {entry_trigger} | SL: {new_sl or 'N/A'} | Target: {new_target or 'N/A'}"
        err = rj.get("errors", [{}])[0].get("message") if isinstance(rj.get("errors"), list) and rj.get("errors") else res.text
        return False, f"GTT Modify Rejected ({res.status_code}): {err}"
    except Exception as e:
        return False, f"GTT Modify Exception: {e}"


def modify_upstox_regular_order(order_id, quantity, price, trigger_price=0.0, order_type="LIMIT", validity="DAY", disclosed_quantity=0):
    token = get_valid_token()
    if not token:
        return False, "Upstox token unavailable."
    clean_oid = str(order_id or "").strip()
    if not clean_oid:
        return False, "Order ID is required."
    clean_type = str(order_type or "LIMIT").strip().upper()
    if clean_type not in ("LIMIT", "MARKET", "SL", "SL-M"):
        clean_type = "LIMIT"
    qty_val = int(quantity)
    if qty_val <= 0:
        return False, "Quantity must be greater than 0."
    price_val = 0.0 if clean_type in ("MARKET", "SL-M") else round_tick(float(price or 0))
    trig_val = round_tick(float(trigger_price or 0)) if clean_type in ("SL", "SL-M") else 0.0
    if clean_type in ("LIMIT", "SL") and price_val <= 0:
        return False, f"Limit price must be > 0 for {clean_type} orders."
    if clean_type in ("SL", "SL-M") and trig_val <= 0:
        return False, f"Trigger price must be > 0 for {clean_type} orders."
    payload = {
        "quantity": qty_val,
        "validity": str(validity or "DAY").strip().upper() or "DAY",
        "price": price_val,
        "order_id": clean_oid,
        "order_type": clean_type,
        "disclosed_quantity": int(disclosed_quantity or 0),
        "trigger_price": trig_val
    }
    try:
        res = HTTP_SESSION.put(
            "https://api-hft.upstox.com/v3/order/modify",
            json=payload,
            headers={"Accept": "application/json", "Content-Type": "application/json", "Authorization": f"Bearer {token}"},
            proxies=get_upstox_proxies(),
            timeout=8
        )
        if res.status_code == 401:
            report_token_stuck("401 on order modify")
        rj = res.json() if res.content else {}
        if res.status_code == 200 and rj.get("status") == "success":
            return True, f"Order {clean_oid} Modified -> {clean_type} | Qty: {qty_val} | Price: ₹{price_val} | Trigger: ₹{trig_val}"
        err = rj.get("errors", [{}])[0].get("message") if isinstance(rj.get("errors"), list) and rj.get("errors") else res.text
        return False, f"Order Modify Rejected ({res.status_code}): {err}"
    except Exception as e:
        return False, f"Order Modify Exception: {e}"


# --- MANUAL AUTHENTICATE BUTTON WIDGET & ENDPOINTS ---
AUTH_WIDGET_HTML = """
<div id="upstox-auth-bar" style="display:flex;flex-wrap:wrap;align-items:center;gap:12px;padding:12px 16px;border:1px solid #cbd5e1;border-radius:8px;background:#f8fafc;font-family:system-ui,-apple-system,sans-serif;font-size:13px;margin-bottom:16px;">
  <div><strong>Upstox Auth:</strong> <span id="auth-status-text">Checking...</span></div>
  <div id="auth-cooldown-text" style="color:#64748b;"></div>
  <button id="btn-manual-auth" type="button" onclick="triggerManualAuth()" style="padding:7px 14px;border:none;border-radius:6px;background:#2563eb;color:#fff;cursor:pointer;font-weight:600;">
    Manual Authenticate
  </button>
  <span id="auth-feedback-msg" style="color:#0f172a;"></span>
</div>
<script>
async function refreshAuthStatus() {
  try {
    const res = await fetch('/api/auth/status');
    const d = await res.json();
    const statusEl = document.getElementById('auth-status-text');
    const cdEl = document.getElementById('auth-cooldown-text');
    statusEl.textContent = d.has_valid_token ? 'AUTHENTICATED' : d.status;
    statusEl.style.color = d.has_valid_token ? '#15803d' : '#b91c1c';
    cdEl.textContent = d.cooldown_remaining_sec > 0 ? `(Cooldown: ${d.cooldown_remaining_sec}s)` : '';
  } catch (e) {
    document.getElementById('auth-status-text').textContent = 'Error';
  }
}

async function triggerManualAuth() {
  const btn = document.getElementById('btn-manual-auth');
  const msgEl = document.getElementById('auth-feedback-msg');
  btn.disabled = true;
  btn.textContent = 'Authenticating...';
  msgEl.textContent = '';
  try {
    const res = await fetch('/api/auth/manual-login', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({clear_cooldown: false})
    });
    const d = await res.json();
    msgEl.textContent = d.message;
    msgEl.style.color = d.success ? '#15803d' : '#b91c1c';
  } catch (e) {
    msgEl.textContent = 'Request failed: ' + e;
    msgEl.style.color = '#b91c1c';
  } finally {
    btn.disabled = false;
    btn.textContent = 'Manual Authenticate';
    refreshAuthStatus();
  }
}

refreshAuthStatus();
setInterval(refreshAuthStatus, 10000);
</script>
"""


@app.route("/api/auth/status", methods=["GET"])
def api_auth_status():
    token = load_session_token()
    rem = cooldown_remaining_seconds()
    return jsonify({
        "has_valid_token": bool(token),
        "status": "COOLDOWN" if rem > 0 else ("AUTHENTICATED" if token else AUTH_COOLDOWN["status"]),
        "cooldown_remaining_sec": rem,
        "consecutive_failures": AUTH_COOLDOWN["consecutive_failures"],
        "stuck_detections": AUTH_COOLDOWN["stuck_detections"],
        "auto_recoveries": AUTH_COOLDOWN["auto_recoveries"],
        "last_error": AUTH_COOLDOWN["last_error"],
        "last_success_ist": (
            datetime.fromtimestamp(AUTH_COOLDOWN["last_success_time"], tz=IST).strftime("%Y-%m-%d %H:%M:%S IST")
            if AUTH_COOLDOWN["last_success_time"] > 0 else None
        ),
    })


@app.route("/api/auth/manual-login", methods=["POST"])
def api_auth_manual_login():
    data = request.get_json(silent=True) or {}
    if data.get("clear_cooldown") is True:
        AUTH_COOLDOWN["last_failure_time"] = 0.0
    invalidate_session()
    token = perform_single_auth(force_refresh=True, manual_trigger=True)
    ok = bool(token)
    msg = "Upstox authentication succeeded and token cached." if ok else (AUTH_COOLDOWN["last_error"] or "Authentication failed.")
    return jsonify({
        "success": ok,
        "message": msg,
        "has_valid_token": bool(load_session_token()),
        "cooldown_remaining_sec": cooldown_remaining_seconds(),
        "last_error": AUTH_COOLDOWN["last_error"],
    }), (200 if ok else 400)


@app.route("/", methods=["GET"])
def home():
    return render_template_string(
        f"""<!doctype html>
        <html>
          <head><title>Upstox Algo Auth</title></head>
          <body style="font-family:system-ui,-apple-system,sans-serif;padding:24px;max-width:900px;margin:auto;">
            <h2>Upstox Algo Authentication &amp; Recovery</h2>
            {AUTH_WIDGET_HTML}
          </body>
        </html>"""
    )


@app.route("/auth-panel", methods=["GET"])
def auth_panel():
    return render_template_string(
        f"<!doctype html><html><head><title>Upstox Auth</title></head><body style='padding:24px;'>{AUTH_WIDGET_HTML}</body></html>"
    )


@app.errorhandler(404)
def handle_not_found(e):
    if request.path.startswith("/api/"):
        return jsonify({"success": False, "error": f"Endpoint not found: {request.path}"}), 404
    return redirect("/")


# ==============================================================================
# PASTE THE REMAINING LINES OF YOUR ORIGINAL main.py BELOW THIS LINE
# (starting after `def process_dynamic_sl_and_target(positions, gtt_orders, default_sl_pct=None, default_tar...`)
# ==============================================================================


start_auth_watchdog(interval_sec=60)

if __name__ == "__main__":
    port = int(os.getenv("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, debug=False)
