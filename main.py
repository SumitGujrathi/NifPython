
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
    os.getenv("POSITOIN_PAGE_PASSWORD")
    or os.getenv("POSITION_PAGE_PASSWORD")
    or ""
).strip()

# Deterministic secret key so sessions stay valid across Gunicorn workers on Render
_SECRET_SEED = (
    os.getenv("FLASK_SECRET_KEY")
    or f"upstox-positions-auth-{POSITION_PAGE_PASSWORD}-{CLIENT_SECRET or 'default-key'}"
)
app.secret_key = hashlib.sha256(_SECRET_SEED.encode("utf-8")).hexdigest()
app.permanent_session_lifetime = timedelta(hours=12)

SESSION_FILE_PATH = "/tmp/upstox_session.json"
AUTO_ORDER_STATE_PATH = "/tmp/upstox_auto_order_state.json"
DYNAMIC_TSL_STATE_PATH = "/tmp/upstox_dynamic_tsl_state.json"
AUTH_THREAD_LOCK = threading.Lock()
ORDER_EXECUTION_LOCK = threading.Lock()
CACHE_LOCK = threading.Lock()

IST = timezone(timedelta(hours=5, minutes=30))
DUPLICATE_COOLDOWN_SECONDS = 450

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

AUTH_COOLDOWN = {"last_failure_time": 0, "cooldown_duration": 1500}

# --- PERSISTENT HTTP CONNECTION POOL ---
HTTP_SESSION = requests.Session()
_http_adapter = HTTPAdapter(pool_connections=30, pool_maxsize=30, max_retries=0)
HTTP_SESSION.mount("https://", _http_adapter)
HTTP_SESSION.mount("http://", _http_adapter)

# --- IN-MEMORY STALE-WHILE-REVALIDATE (SWR) CACHES ---
EXPIRY_CACHE = {}                 # symbol ->{"ts": float, "expiries": list}
CHAIN_CACHE = {}                  # (instrument_key, expiry) ->{"ts": float, "data": list}
CHAIN_REFRESH_INFLIGHT = set()
DASHBOARD_CFG_CACHE = {"ts": 0.0, "cfg": None, "latency_ms": 0}
HISTORY_CACHE = {}                # sheet_key ->{"ts": float, "snapshots": list}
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

# --- SESSION MANAGEMENT ---
def load_session_token():
    try:
        if os.path.exists(SESSION_FILE_PATH):
            with open(SESSION_FILE_PATH, "r") as f:
                data = json.load(f)
                if time.time() - data.get("generated_at", 0) < 43200:
                    return data.get("access_token")
    except Exception:
        pass
    if ENV_ACCESS_TOKEN and ENV_ACCESS_TOKEN.strip():
        return ENV_ACCESS_TOKEN.strip()
    return None

def save_session_token(token):
    try:
        with open(SESSION_FILE_PATH, "w") as f:
            json.dump({"access_token": token, "generated_at": time.time()}, f)
    except Exception:
        pass

def invalidate_session():
    if os.path.exists(SESSION_FILE_PATH):
        try:
            os.remove(SESSION_FILE_PATH)
        except Exception:
            pass

def perform_single_auth(force_refresh=False):
    with AUTH_THREAD_LOCK:
        if not force_refresh:
            existing = load_session_token()
            if existing:
                return existing
        now = time.time()
        if now - AUTH_COOLDOWN["last_failure_time"] < AUTH_COOLDOWN["cooldown_duration"]:
            return None
        if not all([CLIENT_ID, USER_ID, PIN, TOTP_KEY]):
            return ENV_ACCESS_TOKEN.strip() if (ENV_ACCESS_TOKEN and ENV_ACCESS_TOKEN.strip()) else None
        try:
            clean_totp = str(TOTP_KEY).strip().upper().replace(" ", "").replace("-", "")
            totp_code = str(pyotp.TOTP(clean_totp).now()).zfill(6)
            res = HTTP_SESSION.post(
                "https://api.upstox.com/v2/totp-login/authorization/token",
                json={"totp": totp_code, "pin": str(PIN).strip()},
                headers={"accept": "application/json", "Content-Type": "application/json", "x-api-key": str(CLIENT_ID).strip()},
                proxies=get_upstox_proxies(),
                timeout=8
            )
            if res.status_code == 200:
                jd = res.json()
                token = jd.get("access_token") or jd.get("data", {}).get("access_token")
                if token:
                    save_session_token(token)
                    AUTH_COOLDOWN["last_failure_time"] = 0
                    return token
            AUTH_COOLDOWN["last_failure_time"] = time.time()
        except Exception:
            AUTH_COOLDOWN["last_failure_time"] = time.time()
        return None

def get_valid_token():
    return load_session_token() or perform_single_auth()

# --- STATIC IP CHECK&REGISTRATION ---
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
            invalidate_session()
            new_tok = perform_single_auth(force_refresh=True)
            note = "Session refreshed via TOTP." if new_tok else "Please re-authenticate."
            return True, f"Static IP Registered ({clean_p})! {note}"
        err = rj.get("errors", [{}])[0].get("message") if isinstance(rj.get("errors"), list) and rj.get("errors") else res.text
        return 
