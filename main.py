
#!/usr/bin/env python3
"""
╔══════════════════════════════════════════╗
║        ZONEX X OTP BOT v4.8              ║
║  Channel Gate · Key Entry · Time Plans   ║
║  Referral · Multi-Firebase · Admin Panel ║
║  🎛 Advanced Active Control System       ║
╚══════════════════════════════════════════╝
"""

import os, re, json, logging, string, random, asyncio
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
BOT_DEV        = "@zonexarmy"
DATA_FILE      = "bot/data.json"
AUTO_REFRESH   = 10

# ─── Firebase Configuration ──────────────────────────────────────────────────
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

GAPI_KEY    = FIREBASE_CONFIG["apiKey"]
FS_PROJECT  = FIREBASE_CONFIG["projectId"]
FS_RTDB_URL = f"https://{FS_PROJECT}-default-rtdb.firebaseio.com/bot_data.json"

DEVICES_PER_PAGE = 6
WELCOME_HOURS    = 1

CHANNELS = ["zonexarmy", "SMARTEARNERS011"]
CH_NAMES = {
    "zonexarmy": "𝐙𝐎𝐍𝐄𝐗 𝐀𝐫𝐞𝐚 💸💸",
    "SMARTEARNERS011": "SMART EARNERS",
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

# ─── Refresh lock & Active Control State ─────────────────────────────────────
_refresh_lock: asyncio.Lock = None
SYSTEM_ACTIVE: bool = False   # 🎛 Default STOPPED, Admin ko START karna hoga

# ─── Key generator ────────────────────────────────────────────────────────────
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
        "system_active": False,   # 🎛 Default STOPPED
    }

def load_data() -> dict:
    try:
        if os.path.exists(DATA_FILE):
            with open(DATA_FILE) as f:
                d = json.load(f)
            d.pop("activation_codes", None)
            for uid, u in d.get("users", {}).items():
                u.setdefault("key",            _gen_key_raw())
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
            d.setdefault("system_active", False)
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
    if not GAPI_KEY:
        return
    try:
        payload = json.dumps(d, separators=(",", ":"))
        url = f"{FS_RTDB_URL}?auth={GAPI_KEY}"
        async with _get_session().put(url, data=payload,
                         headers={"Content-Type": "application/json"}) as r:
            if r.status not in (200, 201):
                body = await r.text()
                logger.warning(f"❌ Firebase RTDB save failed: {r.status} - {body[:200]}")
    except Exception as e:
        logger.warning(f"❌ Firebase RTDB push error: {e}")

async def _load_firestore() -> bool:
    if not GAPI_KEY:
        return False
    try:
        url = f"{FS_RTDB_URL}?auth={GAPI_KEY}"
        async with _get_session().get(url) as r:
            if r.status == 200:
                d = await r.json()
                if not isinstance(d, dict):
                    return False
                d.pop("activation_codes", None)
                for uid, u in d.get("users", {}).items():
                    u.setdefault("key",            _gen_key_raw())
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
                d.setdefault("system_active",    False)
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
SYSTEM_ACTIVE = bool(data.get("system_active", False))   # 🎛 sync from storage

async def _sync_from_firebase_on_startup():
    loaded = await _load_firestore()
    if not loaded:
        logger.info("⚠️ Using local data.json")

# ─── Helper functions ─────────────────────────────────────────────────────────
def get_referral_hours() -> float:
    return float(data.get("referral_hours", 1))

# ─── Cache ────────────────────────────────────────────────────────────────────
device_cache: dict   = {}
otp_cache:    dict   = {}
last_refresh         = "Never"
fb_last_sync: dict   = {}
fb_conn_status: dict = {}

# ─── Global HTTP session ─────────────────────────────────────────────────────
_http_session: Optional[aiohttp.ClientSession] = None

def _get_session() -> aiohttp.ClientSession:
    global _http_session
    if _http_session is None or _http_session.closed:
        connector = aiohttp.TCPConnector(
            limit=30, ttl_dns_cache=300, enable_cleanup_closed=True
        )
        _http_session = aiohttp.ClientSession(
            connector=connector, timeout=aiohttp.ClientTimeout(total=10)
        )
    return _http_session

# ─── Time helpers ─────────────────────────────────────────────────────────────
IST = timezone(timedelta(hours=5, minutes=30))

def now_dt() -> datetime:
    return datetime.now(IST).replace(tzinfo=None)

def now_str() -> str:
    return now_dt().strftime("%Y-%m-%d %H:%M:%S")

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
    if h >= 24:
        return f"✅ {h//24}d {h%24}h {m}m"
    return f"✅ {h}h {m}m"

def time_left_detailed(uid: int) -> str:
    if is_admin(uid): return "∞ Unlimited"
    exp = expires_dt(uid)
    if not exp: return "❌ No Access"
    diff = exp - now_dt()
    if diff.total_seconds() <= 0:
        return f"⏰ Expired ({exp.strftime('%d/%m %H:%M')})"
    h = int(diff.total_seconds() // 3600)
    m = int((diff.total_seconds() % 3600) // 60)
    exp_str = exp.strftime('%d/%m/%Y %H:%M')
    if h >= 24:
        return f"✅ {h//24}d {h%24}h {m}m left\n   📅 Expires: {exp_str}"
    return f"✅ {h}h {m}m left\n   📅 Expires: {exp_str}"

def add_hours(uid: int, hours: float):
    exp = expires_dt(uid)
    base = now_dt() if (not exp or exp < now_dt()) else exp
    new_exp = base + timedelta(hours=hours)
    if new_exp < now_dt() and hours < 0:
        new_exp = now_dt() - timedelta(seconds=1)
    data["users"][str(uid)]["expires_at"] = new_exp.strftime("%Y-%m-%d %H:%M:%S")
    save_data(data)

# ─── User helpers ─────────────────────────────────────────────────────────────
def is_admin(uid: int) -> bool:
    return uid in ADMIN_IDS

def is_banned(uid: int) -> bool:
    return bool(data["users"].get(str(uid), {}).get("banned", False))

def has_access(uid: int) -> bool:
    if is_admin(uid): return True
    if is_banned(uid): return False
    exp = expires_dt(uid)
    return bool(exp and exp > now_dt())

def ensure_user(uid: int, username: str, name: str, referred_by: Optional[int] = None) -> dict:
    uid_s = str(uid)
    if uid_s not in data["users"]:
        key = _gen_key_raw()
        while any(u.get("key") == key for u in data["users"].values()):
            key = _gen_key_raw()
        data["users"][uid_s] = {
            "username": username or "", "name": name or "",
            "joined": now_str(), "key": key,
            "expires_at": None, "referred_by": referred_by,
            "referral_count": 0, "channels_done": False,
            "key_verified": False, "banned": False,
        }
        save_data(data)
    return data["users"][uid_s]

def get_key(uid: int) -> str:
    return data["users"].get(str(uid), {}).get("key", "—")

# ─── Channel helpers ──────────────────────────────────────────────────────────
async def check_channels(bot, uid: int) -> tuple[bool, list[str]]:
    missing = []
    for ch in CHANNELS:
        try:
            m = await bot.get_chat_member(f"@{ch}", uid)
            if m.status in (ChatMember.LEFT, ChatMember.BANNED):
                missing.append(ch)
        except TelegramError:
            pass
    return len(missing) == 0, missing

def kb_channels(missing: list[str]) -> InlineKeyboardMarkup:
    rows = []
    for ch in missing:
        rows.append([InlineKeyboardButton(CH_NAMES.get(ch, f"@{ch}"), url=f"https://t.me/{ch}")])
    rows.append([InlineKeyboardButton("✅ Continue Verify", callback_data="check_join")])
    return InlineKeyboardMarkup(rows)

# ─── OTP helpers ──────────────────────────────────────────────────────────────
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
        r'\b(\d{6})\b', r'\b(\d{8})\b', r'\b(\d{5})\b', r'\b(\d{4})\b',
    ]
    skip = {'2023','2024','2025','2026','1234','0000','1111','12345','123456','000000'}
    for p in pats:
        m = re.search(p, text, re.IGNORECASE)
        if m and m.group(1) not in skip:
            return m.group(1)
    return None

def fmt_ts(ts) -> str:
    try:
        if isinstance(ts, (int, float)):
            t = int(ts)
            if t < 1e12: t *= 1000
            return (datetime.utcfromtimestamp(t/1000) + timedelta(hours=5, minutes=30)).strftime("%d/%m/%Y %H:%M")
        if isinstance(ts, str) and ts.strip():
            clean = ts.replace(" | ", " ").replace("|", " ").strip()
            for fmt in ("%Y-%m-%dT%H:%M:%S", "%d/%m/%Y %H:%M:%S", "%d-%m-%Y %H:%M:%S", "%Y-%m-%d %H:%M:%S"):
                try: return datetime.strptime(clean[:19], fmt).strftime("%d/%m/%Y %H:%M")
                except: pass
            return clean[:16]
    except: pass
    return "—"

# ─── Firebase ─────────────────────────────────────────────────────────────────
async def fb_get(url: str, path: str, key: str = "") -> Optional[dict]:
    base = url.rstrip("/")
    ep   = f"{base}/{path}.json" + (f"?auth={key}" if key else "")
    try:
        async with _get_session().get(ep) as r:
            return await r.json() if r.status == 200 else None
    except Exception as e:
        logger.warning(f"fb_get [{path}]: {e}")
    return None

async def refresh_clients_only(cfg: dict):
    if not SYSTEM_ACTIVE:
        return
    url, key, label = cfg["url"], cfg.get("key", ""), cfg["label"]
    clients = await fb_get(url, "clients", key)
    if not isinstance(clients, dict):
        return
    devs = {}
    for dev_id, info in clients.items():
        if not isinstance(info, dict): continue
        sims = info.get("sims") or {}
        sl   = sims if isinstance(sims, list) else list(sims.values())
        def _pick(*vals):
            for v in vals:
                s = str(v).strip()
                if s and s not in ("None", "none", "", "—", "-", "Unknown", "unknown", "null"):
                    return s
            return "—"
        sim_phone = (sl[0].get("phoneNumber") or sl[0].get("phone") or sl[0].get("number", "")) if sl else ""
        phone = _pick(info.get("mobNo"), info.get("phoneNumber"), info.get("phone"),
                      info.get("mobile"), info.get("Mobile"), info.get("phone_number"), sim_phone)
        
        phone_ok  = _has_valid_phone({"phone": phone})
        fb_status = bool(info.get("status") or info.get("isOnline") or info.get("is_online") or info.get("online"))
        is_online = fb_status and phone_ok
        ts_raw    = (info.get("lastSeen") or info.get("last_seen") or info.get("lastOnline") or "")
        
        devs[dev_id] = {
            "online": is_online, "phone": phone,
            "name": str(info.get("modelName") or info.get("model") or dev_id),
            "battery": str(info.get("battery", "—")),
            "android": str(info.get("androidV") or info.get("androidVersion", "—")),
            "network": str(info.get("service_provider") or info.get("provider", "—")),
            "ip": str(info.get("ip_address", "—")),
            "last_seen": fmt_ts(ts_raw),
        }
    
    if not SYSTEM_ACTIVE:
        return  # stopped mid-refresh
    device_cache[label]   = devs
    fb_last_sync[label]   = now_dt().strftime("%H:%M:%S")
    if label not in fb_conn_status:
        fb_conn_status[label] = "ok"

async def refresh_all():
    global last_refresh, _refresh_lock
    if not SYSTEM_ACTIVE:
        return
    if _refresh_lock is None:
        _refresh_lock = asyncio.Lock()
    if _refresh_lock.locked():
        async with _refresh_lock:
            return
    async with _refresh_lock:
        async def _safe(cfg):
            try:
                await refresh_clients_only(cfg)
            except Exception as e:
                logger.error(f"Refresh [{cfg['label']}]: {e}")
                fb_conn_status[cfg["label"]] = "error"
        await asyncio.gather(*[_safe(cfg) for cfg in data["firebase_configs"]])
        if not SYSTEM_ACTIVE: return
        last_refresh = now_dt().strftime("%H:%M:%S")

# ─── Stats ────────────────────────────────────────────────────────────────────
def _normalize_phone(ph: str) -> str:
    ph = str(ph).strip()
    digits = re.sub(r"[\s\-\.\(\)]", "", ph)
    pure = digits.lstrip("+")
    if not pure.isdigit(): return ph
    if len(pure) == 10 and pure[0] in "6789": return f"+91{pure}"
    if len(pure) == 12 and pure.startswith("91"): return f"+{pure}"
    if digits.startswith("+"): return digits
    return f"+{pure}"

def _has_valid_phone(info: dict) -> bool:
    ph = str(info.get("phone", "")).strip()
    if not ph: return False
    low = ph.lower()
    bad_words = {"unknown", "none", "null", "n/a", "na", "no number", "not available", "unavailable", "undefined", "invalid"}
    if low in bad_words or low in ("—", "-", "–"): return False
    if low.endswith("new"): return False
    
    # ✅ FIX: Space aur dash ko remove karke check karo, taaki valid numbers reject na ho
    stripped = re.sub(r"[\s\-\.\(\)]", "", ph).lstrip("+")
    if not stripped.isdigit(): return False
    if len(stripped) < 6: return False
    return True

def count_online() -> int:
    if not SYSTEM_ACTIVE: return 0
    return sum(1 for dm in device_cache.values() for d in dm.values() if d.get("online") and _has_valid_phone(d))

def count_total() -> int:
    if not SYSTEM_ACTIVE: return 0
    return sum(len(dm) for dm in device_cache.values())

def count_otps() -> int:
    if not SYSTEM_ACTIVE: return 0
    return sum(len(ol) for om in otp_cache.values() for ol in om.values())

def all_online() -> list:
    if not SYSTEM_ACTIVE: return []
    return [(lb, did, info) for lb, dm in device_cache.items() for did, info in dm.items() if info.get("online") and _has_valid_phone(info)]

def resolve_label(esc: str) -> str:
    for cfg in data["firebase_configs"]:
        if cfg["label"].replace(":","_") == esc or cfg["label"] == esc:
            return cfg["label"]
    return esc

# ─── Text builders ────────────────────────────────────────────────────────────
def txt_welcome_panel(name: str, uid: int) -> str:
    tl  = time_left_str(uid)
    on  = count_online()
    otp = count_otps()
    dbs = len(data['firebase_configs'])
    return (
        f"🤖 <b>ZONEX X OTP Bot</b>\n{'━'*28}\n\n"
        f"👋 Hey, <b>{name}!</b>\n⏱ Access  ›  <b>{tl}</b>\n\n"
        f"<b>📡 Live Status</b>\n"
        f"  ├ 🟢 Online   <code>{on}</code> device{'s' if on!=1 else ''}\n"
        f"  ├ 🔑 OTPs     <code>{otp}</code>\n"
        f"  └ 🔥 Firebase  <code>{dbs}</code> DB\n\n"
        f"<i>🕐 Last sync: {last_refresh}  ·  auto {AUTO_REFRESH}s</i>"
    )

def txt_device_card(label: str, dev_id: str) -> str:
    info  = device_cache.get(label, {}).get(dev_id, {})
    otps  = otp_cache.get(label, {}).get(dev_id, [])
    phone = _normalize_phone(info.get('phone','—'))
    header = (
        f"📱 <b><code>{phone}</code></b>  <i>(tap to copy)</i>\n{'━'*28}\n"
        f"🔋 Battery  ›  <code>{str(info.get('battery','—'))}</code>\n"
        f"🤖 Android  ›  <code>{str(info.get('android','—'))}</code>\n"
        f"📡 Network  ›  <code>{str(info.get('network','—'))}</code>\n"
        f"🌐 IP       ›  <code>{str(info.get('ip','—'))}</code>\n"
        f"🕐 Last Seen›  <code>{str(info.get('last_seen','—'))}</code>\n"
        f"🔥 DB       ›  <code>{label}</code>\n\n"
        f"<b>🔑 Latest OTP</b>\n{'─'*28}"
    )
    if otps:
        e = otps[0]
        return header + f"\n  ⚡ <b><code>{e['otp']}</code></b>\n  📤 <i>{e['sender']}</i>\n  🕐 {e['time']}"
    return header + "\n  ❌ <i>Koi recent OTP nahi mila</i>"

def txt_user_panel(uid: int) -> str:
    u    = data["users"].get(str(uid), {})
    key  = u.get("key","—")
    refs = u.get("referral_count", 0)
    rh   = get_referral_hours()
    tl   = time_left_detailed(uid)
    return (
        f"🔑 <b>KEY SYSTEM</b>\n{'━'*28}\n\n"
        f"🆔 User ID\n   <code>{uid}</code>\n\n"
        f"⏱ Access Status\n   <b>{tl}</b>\n\n"
        f"🗝 Permanent Key\n   <code>{key}</code>\n\n"
        f"👥 Referrals  ›  <b>{refs}</b>  <i>(+{int(refs*rh)}h earned)</i>\n{'─'*28}\n"
        f"<i>Key kabhi nahi badlegi — sirf tumhari hai 🔒</i>"
    )

def txt_stats() -> str:
    active = sum(1 for s, u in data["users"].items() if has_access(int(s)))
    on, tot, otp = count_online(), count_total(), count_otps()
    return (
        f"📊 <b>System Stats</b>\n{'━'*28}\n\n"
        f"<b>Devices</b>\n  ├ 🟢 Online    <code>{on}</code>\n  └ 📱 Total     <code>{tot}</code>\n\n"
        f"<b>Data</b>\n  ├ 🔑 OTPs      <code>{otp}</code>\n  └ 🔥 Firebase  <code>{len(data['firebase_configs'])}</code> DB\n\n"
        f"<b>Users</b>\n  ├ 👥 Total     <code>{len(data['users'])}</code>\n  └ ✅ Active    <code>{active}</code>\n\n"
        f"<i>🕐 Last sync: {last_refresh}</i>"
    )

def txt_expired(name: str) -> str:
    rh = get_referral_hours()
    return (
        f"⏰ <b>Access Khatam!</b>\n{'━'*28}\n\n"
        f"Arre <b>{name}</b>, tumhara time khatam ho gaya! 😔\n\n"
        f"<b>Wapas aane ke 2 tarike:</b>\n\n"
        f"💰 <b>Buy Key</b>\n   Plan kharido, turant access milega\n\n"
        f"👥 <b>Refer & Earn</b>\n   Ek dost = FREE <b>+{rh:.0f}h</b> access! Bilkul free!\n{'─'*28}\n"
        f"<i>Refer link ke liye 👇 button dabao</i>"
    )

def txt_active_control() -> str:
    status_icon = "🟢" if SYSTEM_ACTIVE else "🔴"
    status_txt  = "RUNNING" if SYSTEM_ACTIVE else "STOPPED"
    total_dbs   = len(data["firebase_configs"])
    total_on    = count_online()
    total_dev   = count_total()
    sync_txt    = last_refresh if SYSTEM_ACTIVE else "—"

    lines = [
        "🎛 <b>Active Control System</b>", f"{'━'*28}",
        f"⚙️ <b>System Status:</b> {status_icon} <b>{status_txt}</b>", f"{'─'*28}",
        f"📊 Total Firebase DBs : <code>{total_dbs}</code>",
        f"🟢 Online Devices     : <code>{total_on:02d}</code>",
        f"📱 Total Devices      : <code>{total_dev:02d}</code>",
        f"🕐 Last Global Sync   : <code>{sync_txt}</code>", f"{'─'*28}",
        "<b>📋 Per-Firebase Counts:</b>",
    ]
    for i, cfg in enumerate(data["firebase_configs"], 1):
        lb = cfg["label"]
        on_c   = _fb_online_count(lb)
        tot_c  = _fb_total_count(lb)
        sync_s = fb_last_sync.get(lb, "—") if SYSTEM_ACTIVE else "—"
        lines.append(f"\n  {i}. 🔥 <b>{lb}</b>\n     🟢 <code>{on_c:02d}</code> online  ·  📱 <code>{tot_c:02d}</code> total  ·  🕐 <code>{sync_s}</code>")
    return "\n".join(lines)

def _fb_online_count(label: str) -> int:
    if not SYSTEM_ACTIVE: return 0
    return sum(1 for d in device_cache.get(label, {}).values() if d.get("online") and _has_valid_phone(d))

def _fb_total_count(label: str) -> int:
    if not SYSTEM_ACTIVE: return 0
    return len(device_cache.get(label, {}))

def txt_firebase_panel() -> str:
    lines = [
        "🔥 <b>Firebase Management</b>", f"{'━'*28}",
        f"📊 DBs: <b>{len(data['firebase_configs'])}</b>  ·  🟢 Online: <b>{count_online()}</b>  ·  📱 Total: <b>{count_total()}</b>",
        f"🕐 Last Global Sync: <code>{last_refresh}</code>", f"{'─'*28}",
    ]
    for i, cfg in enumerate(data["firebase_configs"], 1):
        lb      = cfg["label"]
        on_c    = _fb_online_count(lb)
        tot_c   = _fb_total_count(lb)
        key_txt = "🔑 Key" if cfg.get("key") else "🌐 Public"
        st      = fb_conn_status.get(lb, "")
        st_icon = "🟢" if st == "ok" else ("🔴" if st in ("error", "auth", "timeout") else "⏳")
        sync_t  = fb_last_sync.get(lb, "—")
        lines.append(f"{i}. {st_icon} <b>{lb}</b>  [{key_txt}]\n   🟢 <code>{on_c}</code> online · 📱 <code>{tot_c}</code> total · 🕐 <code>{sync_t}</code>")
    return "\n".join(lines)

# ─── Keyboards ────────────────────────────────────────────────────────────────
def kb_main(uid: int) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton("📱 Online Devices", callback_data="online:0"), InlineKeyboardButton("📊 Statistics", callback_data="stats")],
        [InlineKeyboardButton("🔑 KEY SYSTEM", callback_data="user_panel"), InlineKeyboardButton("🔄 Refresh", callback_data="refresh")],
    ]
    if is_admin(uid):
        rows.append([InlineKeyboardButton("👑 Admin Panel", callback_data="admin")])
    return InlineKeyboardMarkup(rows)

def kb_back(page: str = "main_menu") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Menu", callback_data=page), InlineKeyboardButton("🔄 Refresh", callback_data="refresh")]])

def kb_online(devices: list, page: int) -> InlineKeyboardMarkup:
    start = page * DEVICES_PER_PAGE
    chunk = devices[start:start+DEVICES_PER_PAGE]
    rows  = []
    for i in range(0, len(chunk), 2):
        row = []
        for lb, did, info in chunk[i:i+2]:
            cnt  = len(otp_cache.get(lb,{}).get(did,[]))
            ph   = _normalize_phone(info.get("phone","—"))
            ph_short = ph[-10:] if ph != "—" else "—"
            esc  = lb.replace(":","_")
            row.append(InlineKeyboardButton(f"🟢 {ph_short} [{cnt}🔑]", callback_data=f"dev:{esc}:{did}:{page}"))
        rows.append(row)
    nav, total = [], max(1,(len(devices)+DEVICES_PER_PAGE-1)//DEVICES_PER_PAGE)
    if page > 0: nav.append(InlineKeyboardButton("◀️", callback_data=f"online:{page-1}"))
    nav.append(InlineKeyboardButton(f"📄 {page+1}/{total}", callback_data=f"pgsel:{page}:{total}"))
    if start+DEVICES_PER_PAGE < len(devices): nav.append(InlineKeyboardButton("▶️", callback_data=f"online:{page+1}"))
    if nav: rows.append(nav)
    rows.append([InlineKeyboardButton("🏠 Menu", callback_data="main_menu"), InlineKeyboardButton("🔄 Refresh", callback_data="refresh")])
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

def kb_admin() -> InlineKeyboardMarkup:
    pending_count = sum(1 for p in data.get("pending_payments", {}).values() if p.get("status") == "pending")
    pend_label = f"📋 Payments ({pending_count})" if pending_count else "📋 Payments"
    maint = data.get("maintenance", False)
    maint_label = "🟢 Maintenance: OFF" if not maint else "🔴 Maintenance: ON"
    ac_label = "🟢 Active Control" if SYSTEM_ACTIVE else "🔴 Active Control (STOP)"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔥 Firebase DBs", callback_data="adm_firebase"), InlineKeyboardButton("👥 Users", callback_data="adm_users")],
        [InlineKeyboardButton("💰 Pricing Plans", callback_data="adm_plans"), InlineKeyboardButton("📢 Broadcast", callback_data="adm_broadcast")],
        [InlineKeyboardButton("⏱ Time (Add/Ghata)", callback_data="adm_add_time"), InlineKeyboardButton("📊 Stats", callback_data="stats")],
        [InlineKeyboardButton("🎁 Refer Reward", callback_data="adm_refer_hours"), InlineKeyboardButton("💳 Set UPI", callback_data="adm_set_upi")],
        [InlineKeyboardButton("📸 Set QR Code", callback_data="adm_set_qr"), InlineKeyboardButton(pend_label, callback_data="adm_pending")],
        [InlineKeyboardButton("🚫 Ban / Unban", callback_data="adm_ban_list"), InlineKeyboardButton(maint_label, callback_data="adm_maintenance")],
        [InlineKeyboardButton(ac_label, callback_data="adm_active_control")],
        [InlineKeyboardButton("🏠 Menu", callback_data="main_menu")],
    ])

def kb_active_control() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🟢 START", callback_data="ac_start"), InlineKeyboardButton("🔴 STOP", callback_data="ac_stop")],
        [InlineKeyboardButton("🔄 Refresh Status", callback_data="ac_refresh"), InlineKeyboardButton("◀️ Admin", callback_data="admin")],
    ])

def kb_firebase() -> InlineKeyboardMarkup:
    rows = []
    for i, cfg in enumerate(data["firebase_configs"]):
        lb, on_c, tot_c = cfg["label"], _fb_online_count(cfg["label"]), _fb_total_count(cfg["label"])
        st      = fb_conn_status.get(lb, "")
        st_icon = "🟢" if st == "ok" else ("🔴" if st in ("error","auth","timeout") else "⏳")
        key_icon = "🔑" if cfg.get("key") else "🌐"
        rows.append([
            InlineKeyboardButton(f"{st_icon} {lb} {key_icon} · 🟢{on_c}/📱{tot_c}", callback_data="noop"),
            InlineKeyboardButton("🗑 Del", callback_data=f"fb_del:{i}"),
        ])
    rows.append([InlineKeyboardButton("➕ Add Firebase", callback_data="fb_add"), InlineKeyboardButton("📦 Bulk Add", callback_data="fb_bulk_add")])
    rows.append([InlineKeyboardButton("🔄 Refresh", callback_data="fb_refresh"), InlineKeyboardButton("◀️ Admin", callback_data="admin")])
    return InlineKeyboardMarkup(rows)

# ─── /start ───────────────────────────────────────────────────────────────────
async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user, uid, name, uname = update.effective_user, update.effective_user.id, update.effective_user.first_name or "User", update.effective_user.username or update.effective_user.first_name or "User"
    ref_uid = next((int(arg[4:]) for arg in (ctx.args or []) if arg.startswith("ref_") and int(arg[4:]) != uid), None)

    if is_admin(uid):
        ensure_user(uid, uname, name)
        await update.message.reply_chat_action("typing")
        if not device_cache and SYSTEM_ACTIVE: asyncio.create_task(refresh_all())
        await update.message.reply_text(txt_welcome_panel(name, uid), reply_markup=kb_main(uid), parse_mode="HTML")
        return ConversationHandler.END

    if is_banned(uid):
        await update.message.reply_text("🚫 <b>Access Denied</b>\n\nAccount ban hai.\n"f"<i>Contact: {ADMIN_USERNAME}</i>", parse_mode="HTML")
        return ConversationHandler.END

    if data.get("maintenance", False):
        await update.message.reply_text("🔧 <b>Bot Maintenance Mode</b>\n\nThodi der baad aana.", parse_mode="HTML")
        return ConversationHandler.END

    ensure_user(uid, uname, name, referred_by=ref_uid)
    u = data["users"][str(uid)]
    await update.message.reply_chat_action("typing")

    all_joined, missing = await check_channels(ctx.bot, uid)
    if not all_joined:
        await update.message.reply_text(f"🤖 <b>ZONEX X OTP Bot</b>\n\n👋 <b>Welcome {name}!</b>\n\nPehle channels join karo 👇", parse_mode="HTML", reply_markup=kb_channels(missing))
        return ConversationHandler.END

    if not u.get("channels_done"):
        add_hours(uid, WELCOME_HOURS)
        u["channels_done"], u["key_verified"] = True, False
        save_data(data)
        key = get_key(uid)
        if ref_uid and str(ref_uid) in data["users"]:
            rh = get_referral_hours()
            add_hours(ref_uid, rh)
            data["users"][str(ref_uid)]["referral_count"] += 1
            save_data(data)
            try: await ctx.bot.send_message(ref_uid, f"🎉 <b>Referral Bonus!</b>\n\n+{rh:.0f} Hour add hua!", parse_mode="HTML")
            except: pass
        await update.message.reply_text(f"🎉 <b>Welcome!</b>\n\n🎁 <b>{WELCOME_HOURS} Hour FREE access mila!</b>\n\n🗝 <b>Key:</b>\n<code>{key}</code>\n\n👆 Key copy karke yahan bhejo.", parse_mode="HTML")
        return WAIT_KEY

    if not u.get("key_verified"):
        await update.message.reply_text(f"🗝 <b>Key Verification</b>\n\nApni key bhejo:\n<code>{get_key(uid)}</code>", parse_mode="HTML")
        return WAIT_KEY

    if not has_access(uid):
        await update.message.reply_text(txt_expired(name), parse_mode="HTML", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("💰 Buy Key", callback_data="buy"), InlineKeyboardButton("👥 Refer & Earn", callback_data="refer")]]))
        return ConversationHandler.END

    if not device_cache and SYSTEM_ACTIVE: await refresh_all()
    await update.message.reply_text(txt_welcome_panel(name, uid), reply_markup=kb_main(uid), parse_mode="HTML")
    return ConversationHandler.END

async def handle_key_entry(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid  = update.effective_user.id
    name = update.effective_user.first_name or "User"
    text = update.message.text.strip()
    correct_key = get_key(uid)

    if text.upper() != correct_key.upper():
        await update.message.reply_text(f"❌ <b>Galat Key!</b>\n\nSahi key:\n<code>{correct_key}</code>", parse_mode="HTML")
        return WAIT_KEY

    data["users"][str(uid)]["key_verified"] = True
    save_data(data)

    if not device_cache and SYSTEM_ACTIVE: await refresh_all()

    await update.message.reply_text(f"✅ <b>Key Verified!</b>\n{'━'*28}\n\n" + txt_welcome_panel(name, uid), reply_markup=kb_main(uid), parse_mode="HTML")
    return ConversationHandler.END

# ─── Button handler ───────────────────────────────────────────────────────────
async def button(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    global last_refresh, SYSTEM_ACTIVE
    q, cb, uid, nm = update.callback_query, update.callback_query.data, update.callback_query.from_user.id, update.callback_query.from_user.first_name

    if not is_admin(uid) and is_banned(uid):
        await q.answer("🚫 Account ban hai!", show_alert=True); return

    if data.get("maintenance", False) and not is_admin(uid):
        await q.answer("🔧 Bot maintenance mein hai!", show_alert=True); return

    # 🎛 Active Control gate
    if not SYSTEM_ACTIVE:
        data_blocked = cb.startswith(("rfr:", "allotp:", "dev:", "online:")) or cb in ("refresh", "fb_refresh")
        if data_blocked:
            msg = "🔴 System is STOPPED. Go to Admin Panel → Active Control → START." if is_admin(uid) else "🔴 System is stopped. Try later."
            await q.answer(msg, show_alert=True); return

    if   cb == "refresh":             await q.answer("🔄 Refreshing...")
    elif cb.startswith("online:"):    await q.answer("📱 Loading devices...")
    elif cb.startswith("rfr:"):       await q.answer("🔍 Checking OTP...")
    elif cb.startswith("allotp:"):    await q.answer("📩 Loading OTPs...")
    elif cb == "admin":               await q.answer("👑 Admin Panel")
    elif cb == "adm_active_control":  await q.answer("🎛 Active Control")
    elif cb == "ac_start":            await q.answer("🟢 Starting system...")
    elif cb == "ac_stop":             await q.answer("🔴 Stopping system...")
    elif cb == "noop":                await q.answer()
    else:                             await q.answer()

    if cb == "check_join":
        all_joined, missing = await check_channels(ctx.bot, uid)
        if not all_joined:
            await q.answer(f"❌ Join nahi kiya: {', '.join(missing)}", show_alert=True); return
        u = data["users"].get(str(uid)) or ensure_user(uid, q.from_user.username or nm, nm)
        ref_uid = u.get("referred_by")
        if not u.get("channels_done"):
            add_hours(uid, WELCOME_HOURS)
            u["channels_done"], u["key_verified"] = True, False
            save_data(data)
            key = get_key(uid)
            await q.edit_message_text(f"🎉 <b>Welcome!</b>\n\n🎁 <b>{WELCOME_HOURS} Hour FREE access mila!</b>\n\n🗝 <b>Key:</b>\n<code>{key}</code>\n\n👆 Key copy karke yahan bhejo.", parse_mode="HTML")
            ctx.user_data["waiting_key"] = True
            if ref_uid and str(ref_uid) in data["users"]:
                rh = get_referral_hours()
                add_hours(ref_uid, rh)
                data["users"][str(ref_uid)]["referral_count"] += 1
                save_data(data)
                try: await ctx.bot.send_message(ref_uid, f"🎉 <b>Referral Bonus!</b>\n\n+{rh:.0f} Hour add hua!", parse_mode="HTML")
                except: pass
        else:
            ctx.user_data["waiting_key"] = True
            await q.edit_message_text(f"🗝 <b>Key Verification</b>\n\nApni key bhejo:\n<code>{get_key(uid)}</code>", parse_mode="HTML")
        return

    if (not is_admin(uid) and not has_access(uid) and cb not in ("buy","refer","noop","check_join") and not cb.startswith("buy_plan:")):
        await q.answer("❌ Access expired!", show_alert=True)
        await q.edit_message_text(txt_expired(nm), parse_mode="HTML", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("💰 Buy Key", callback_data="buy")]]))
        return

    if cb == "main_menu":
        await q.edit_message_text(txt_welcome_panel(nm, uid), reply_markup=kb_main(uid), parse_mode="HTML")
    elif cb.startswith("online:"):
        pg = int(cb.split(":")[1])
        try: await q.edit_message_text("🔄 <b>Syncing all Firebase DBs…</b>", parse_mode="HTML")
        except: pass
        await asyncio.gather(*[refresh_clients_only(cfg) for cfg in data["firebase_configs"]])
        devs = all_online()
        if not devs:
            await q.edit_message_text("🔴 <b>Koi device online nahi</b>", reply_markup=kb_back(), parse_mode="HTML"); return
        await q.edit_message_text(f"📱 <b>Online Devices</b>  ·  <code>{len(devs)}</code> active\n<i>🕐 Sync: {now_dt().strftime('%H:%M:%S')}</i>", reply_markup=kb_online(devs, pg), parse_mode="HTML")
    elif cb.startswith("dev:"):
        parts = cb.split(":", 3)
        lb, did, page = resolve_label(parts[1]), parts[2], int(parts[3]) if len(parts) > 3 else 0
        try: await q.edit_message_text(txt_device_card(lb, did), reply_markup=kb_device(lb, did, page), parse_mode="HTML")
        except: pass
    elif cb == "stats":
        await q.edit_message_text(txt_stats(), reply_markup=kb_back(), parse_mode="HTML")
    elif cb == "refresh":
        await q.edit_message_text("🔄 <b>Syncing with Firebase...</b>", parse_mode="HTML")
        await refresh_all()
        await q.edit_message_text(txt_welcome_panel(nm, uid), reply_markup=kb_main(uid), parse_mode="HTML")
    elif cb == "user_panel":
        if is_admin(uid): await q.edit_message_text(txt_welcome_panel(nm, uid), reply_markup=kb_main(uid), parse_mode="HTML"); return
        await q.edit_message_text(txt_user_panel(uid), reply_markup=kb_user_panel(), parse_mode="HTML")
    elif cb == "my_key":
        await q.edit_message_text(f"🔑 <b>Tumhari Permanent Key</b>\n\n<code>{get_key(uid)}</code>\n\n⏱ Access: <b>{time_left_detailed(uid)}</b>", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("◀️ My Panel", callback_data="user_panel")]]), parse_mode="HTML")
    elif cb == "buy":
        plans = data.get("pricing_plans", [])
        if not plans:
            await q.edit_message_text(f"💰 Koi plan nahi hai.\n👑 Contact: {ADMIN_USERNAME}", parse_mode="HTML", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("◀️ Back", callback_data="user_panel")]])); return
        await q.edit_message_text("💰 <b>Buy Key — Plans</b>\n\nNiche se plan choose karo 👇", reply_markup=kb_plans_user(), parse_mode="HTML")
    elif cb == "refer":
        bot_info = await ctx.bot.get_me()
        link, refs, rh = f"https://t.me/{bot_info.username}?start=ref_{uid}", data["users"].get(str(uid), {}).get("referral_count", 0), get_referral_hours()
        await q.edit_message_text(f"👥 <b>Refer & Earn</b>\n\nHar referral pe <b>+{rh:.0f} Hour</b>!\n\n🔗 <b>Link:</b>\n<code>{link}</code>\n\n✅ Referrals: <b>{refs}</b>\n⏱ Earned: <b>{int(refs*rh)}h</b>", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("◀️ My Panel", callback_data="user_panel")]]), parse_mode="HTML")

    # ══ ADMIN ════════════════════════════════════════════════════════════════
    elif cb == "admin":
        if not is_admin(uid): await q.answer("⛔ Denied!", show_alert=True); return
        active = sum(1 for s, u in data["users"].items() if has_access(int(s)))
        rh = get_referral_hours()
        await q.edit_message_text(f"👑 <b>Admin Panel</b>\n{'─'*28}\n🟢 Online: <code>{count_online()}</code>   📱 Total: <code>{count_total()}</code>\n🔑 OTPs: <code>{count_otps()}</code>     👥 Users: <code>{len(data['users'])}</code>\n🎁 Refer: <code>{rh:.0f}h</code> per referral\n🕐 Refresh: <code>{last_refresh}</code>\n🎛 Active Control: {'🟢 RUNNING' if SYSTEM_ACTIVE else '🔴 STOPPED'}", reply_markup=kb_admin(), parse_mode="HTML")
    
    # 🎛 ACTIVE CONTROL SYSTEM CORE
    elif cb == "adm_active_control":
        if not is_admin(uid): await q.answer("⛔", show_alert=True); return
        await q.edit_message_text(txt_active_control(), reply_markup=kb_active_control(), parse_mode="HTML")

    elif cb == "ac_start":
        if not is_admin(uid): await q.answer("⛔", show_alert=True); return
        if SYSTEM_ACTIVE: await q.answer("ℹ️ Already RUNNING!", show_alert=True); return
        
        await q.edit_message_text("⏳ <b>Starting System...</b>\n\n<i>All Firebase DBs ka inventory sync chal raha hai, wait karo...</i>", parse_mode="HTML")
        SYSTEM_ACTIVE = True
        data["system_active"] = True
        save_data(data)
        
        # Sync all DBs
        async def _start_sync(cfg):
            try: await refresh_clients_only(cfg)
            except Exception as e: logger.warning(f"START sync [{cfg['label']}]: {e}")
        await asyncio.gather(*[_start_sync(cfg) for cfg in data["firebase_configs"]])
        last_refresh = now_dt().strftime("%H:%M:%S")
        
        await q.edit_message_text(txt_active_control(), reply_markup=kb_active_control(), parse_mode="HTML")

    elif cb == "ac_stop":
        if not is_admin(uid): await q.answer("⛔", show_alert=True); return
        if not SYSTEM_ACTIVE: await q.answer("ℹ️ Already STOPPED!", show_alert=True); return
        
        SYSTEM_ACTIVE = False
        data["system_active"] = False
        save_data(data)
        device_cache.clear()
        otp_cache.clear()
        fb_last_sync.clear()
        
        await q.answer("🔴 System STOPPED — all syncs paused.", show_alert=True)
        await q.edit_message_text(txt_active_control(), reply_markup=kb_active_control(), parse_mode="HTML")

    elif cb == "ac_refresh":
        if not is_admin(uid): await q.answer("⛔", show_alert=True); return
        if SYSTEM_ACTIVE:
            async def _r(cfg):
                try: await refresh_clients_only(cfg)
                except Exception: pass
            await asyncio.gather(*[_r(cfg) for cfg in data["firebase_configs"]])
            last_refresh = now_dt().strftime("%H:%M:%S")
        await q.edit_message_text(txt_active_control(), reply_markup=kb_active_control(), parse_mode="HTML")

    elif cb == "adm_firebase":
        if not is_admin(uid): await q.answer("⛔", show_alert=True); return
        await q.edit_message_text(txt_firebase_panel(), reply_markup=kb_firebase(), parse_mode="HTML")

    elif cb.startswith("fb_del:"):
        if not is_admin(uid): await q.answer("⛔", show_alert=True); return
        idx = int(cb.split(":")[1])
        configs = data["firebase_configs"]
        if len(configs) <= 1: await q.answer("❌ Kam se kam ek Firebase rakhna zaroori hai!", show_alert=True); return
        cfg = configs[idx]
        await q.edit_message_text(f"⚠️ <b>Delete Confirm</b>\n\n📝 Name: <b>{cfg['label']}</b>\n\nKya aap sure hain?", parse_mode="HTML", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("✅ Haan, Delete", callback_data=f"fb_del_ok:{idx}")], [InlineKeyboardButton("❌ Cancel", callback_data="fb_del_cancel")]]))

    elif cb.startswith("fb_del_ok:"):
        if not is_admin(uid): await q.answer("⛔", show_alert=True); return
        idx = int(cb.split(":")[1])
        removed = data["firebase_configs"].pop(idx)
        save_data(data)
        lb = removed["label"]
        device_cache.pop(lb, None); otp_cache.pop(lb, None); fb_last_sync.pop(lb, None); fb_conn_status.pop(lb, None)
        await q.edit_message_text(f"✅ <b>Deleted!</b>\n\n<b>{lb}</b> hata diya gaya.", parse_mode="HTML", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔥 Firebase List", callback_data="adm_firebase")]]))

    elif cb == "fb_del_cancel":
        if not is_admin(uid): await q.answer("⛔", show_alert=True); return
        await q.edit_message_text(txt_firebase_panel(), reply_markup=kb_firebase(), parse_mode="HTML")

    elif cb == "fb_refresh":
        if not is_admin(uid): await q.answer("⛔", show_alert=True); return
        await q.edit_message_text("🔄 <b>Refreshing all Firebase DBs…</b>", parse_mode="HTML")
        async def _safe_refresh(cfg):
            try: await refresh_clients_only(cfg)
            except: pass
        await asyncio.gather(*[_safe_refresh(cfg) for cfg in data["firebase_configs"]])
        last_refresh = now_dt().strftime("%H:%M:%S")
        await q.edit_message_text(txt_firebase_panel(), reply_markup=kb_firebase(), parse_mode="HTML")

    elif cb == "fb_add":
        if not is_admin(uid): await q.answer("⛔", show_alert=True); return
        await q.edit_message_text("🔥 <b>Add Firebase — Step 1/2</b>\n\n🌐 <b>Realtime DB URL bhejo:</b>\n\n<i>Example:\nhttps://your-project-default-rtdb.firebaseio.com</i>", parse_mode="HTML", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="adm_firebase")]]))
        ctx.user_data["fb_step"] = "url"

    elif cb == "fb_bulk_add":
        if not is_admin(uid): await q.answer("⛔", show_alert=True); return
        await q.edit_message_text("📦 <b>Bulk Firebase Add</b>\n\nSabhi URLs ek saath paste karo (line by line).\n\nℹ️ <i>Ye sab Public maane jaayenge.</i>\n🔄 <i>Duplicates skip honge.</i>", parse_mode="HTML", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="adm_firebase")]]))
        ctx.user_data["fb_step"] = "bulk"

    elif cb == "adm_users":
        if not is_admin(uid): await q.answer("⛔", show_alert=True); return
        users = data["users"]
        lines = [f"👥 <b>Users ({len(users)})</b>\n"] if users else ["👥 <b>Users</b>\n\nKoi user nahi."]
        for i, (uid_s, u) in enumerate(list(users.items())[:25], 1):
            lines.append(f"{i}. <code>{uid_s}</code> — {u.get('username') or u.get('name','?')}\n   ⏱{time_left_str(int(uid_s))}  👥{u.get('referral_count',0)}refs\n")
        await q.edit_message_text("\n".join(lines), reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⏱ Add/Ghata Time", callback_data="adm_add_time"), InlineKeyboardButton("◀️ Admin", callback_data="admin")]]), parse_mode="HTML")

    elif cb == "adm_add_time":
        if not is_admin(uid): await q.answer("⛔", show_alert=True); return
        await q.edit_message_text("⏱ <b>User ka Time Add / Ghata karo</b>\n\nFormat: <code>USER_ID HOURS</code>\n\n<b>Add:</b> <code>123456789 24</code>\n<b>Ghata:</b> <code>123456789 -6</code>", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="admin")]]), parse_mode="HTML")
        ctx.user_data["awaiting_add_time"] = True

    elif cb == "adm_refer_hours":
        if not is_admin(uid): await q.answer("⛔", show_alert=True); return
        await q.edit_message_text(f"🎁 <b>Referral Reward Setting</b>\n\nAbhi: <b>{get_referral_hours():.0f} hour</b>\n\nNayi value bhejo (sirf number):", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="admin")]]), parse_mode="HTML")
        ctx.user_data["awaiting_refer_hours"] = True

    elif cb == "adm_set_upi":
        if not is_admin(uid): await q.answer("⛔", show_alert=True); return
        await q.edit_message_text(f"💳 <b>UPI ID Set Karo</b>\n\nCurrent: <code>{data.get('upi_id','') or 'Set nahi hai'}</code>\n\nNaya UPI ID bhejo:", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="admin")]]), parse_mode="HTML")
        ctx.user_data["awaiting_upi"] = True

    elif cb == "adm_plans":
        if not is_admin(uid): await q.answer("⛔", show_alert=True); return
        await q.edit_message_text("💰 <b>Pricing Plans</b>\n\nManage karo:", reply_markup=kb_plans_admin(), parse_mode="HTML")

    elif cb.startswith("plan_del:"):
        if not is_admin(uid): await q.answer("⛔", show_alert=True); return
        idx = int(cb.split(":")[1]); plans = data.get("pricing_plans",[])
        if 0 <= idx < len(plans):
            removed = plans.pop(idx); save_data(data)
            await q.answer(f"✅ Hataya: {removed['label']}", show_alert=True)
        await q.edit_message_text("💰 <b>Pricing Plans</b>", reply_markup=kb_plans_admin(), parse_mode="HTML")

    elif cb == "plan_add":
        if not is_admin(uid): await q.answer("⛔", show_alert=True); return
        await q.edit_message_text("💰 <b>New Plan — Step 1/2</b>\n\n⏱ <b>Hours?</b>\n(e.g. 24, 168, 720, 0.5)", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="adm_plans")]]), parse_mode="HTML")
        ctx.user_data["plan_step"] = "hours"

    elif cb == "adm_broadcast":
        if not is_admin(uid): await q.answer("⛔", show_alert=True); return
        await q.edit_message_text(f"📢 <b>Broadcast</b>\n\n<b>{len(data['users'])}</b> users ko message jayega. Type karo:", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="admin")]]), parse_mode="HTML")
        ctx.user_data["awaiting_broadcast"] = True

    elif cb.startswith("pay_ok:"):
        if not is_admin(uid): await q.answer("⛔", show_alert=True); return
        pay_id = cb.split(":", 1)[1]; pay = data.get("pending_payments", {}).get(pay_id)
        if not pay or pay.get("status") != "pending": await q.answer("❌ Invalid/Already processed", show_alert=True); return
        add_hours(pay["user_id"], pay["plan_hours"]); pay["status"] = "approved"; save_data(data)
        try: await q.edit_message_caption(caption=(q.message.caption or "") + f"\n\n✅ <b>APPROVED</b> — {int(pay['plan_hours'])}h added", parse_mode="HTML")
        except: pass
        await q.answer("✅ Approved!", show_alert=True)
        try: await ctx.bot.send_message(pay["user_id"], f"🎉 <b>Payment Approved!</b>\n\n+{int(pay['plan_hours'])} hours added!", parse_mode="HTML")
        except: pass

    elif cb.startswith("pay_no:"):
        if not is_admin(uid): await q.answer("⛔", show_alert=True); return
        pay_id = cb.split(":", 1)[1]; pay = data.get("pending_payments", {}).get(pay_id)
        if not pay or pay.get("status") != "pending": await q.answer("❌ Invalid", show_alert=True); return
        pay["status"] = "rejected"; save_data(data)
        try: await q.edit_message_caption(caption=(q.message.caption or "") + "\n\n❌ <b>REJECTED</b>", parse_mode="HTML")
        except: pass
        await q.answer("❌ Rejected", show_alert=True)
        try: await ctx.bot.send_message(pay["user_id"], f"❌ <b>Payment Rejected</b>\n\nContact admin: {ADMIN_USERNAME}", parse_mode="HTML")
        except: pass

    elif cb == "adm_set_qr":
        if not is_admin(uid): await q.answer("⛔", show_alert=True); return
        await q.edit_message_text(f"📸 <b>Set QR Code</b>\n\n{'✅ Set hai.' if data.get('qr_file_id') else '⚠️ Nahi hai.'}\n\nPhoto bhejo:", parse_mode="HTML", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="admin")]]))
        ctx.user_data["awaiting_qr"] = True

    elif cb == "adm_pending":
        if not is_admin(uid): await q.answer("⛔", show_alert=True); return
        plist = [(pid, p) for pid, p in data.get("pending_payments", {}).items() if p.get("status") == "pending"]
        if not plist: await q.edit_message_text("📋 <b>Pending Payments</b>\n\nKoi nahi. ✅", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("◀️ Admin", callback_data="admin")]]), parse_mode="HTML"); return
        lines = [f"📋 <b>Pending ({len(plist)})</b>\n"]
        for pid, p in list(plist)[-10:]: lines.append(f"\n🆔 <code>{pid}</code>\n👤 {p['user_name']} · <code>{p['user_id']}</code>\n📦 {p['plan_label']} — ₹{p['plan_price']}\n")
        await q.edit_message_text("".join(lines), reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("◀️ Admin", callback_data="admin")]]), parse_mode="HTML")

    elif cb == "adm_ban_list":
        if not is_admin(uid): await q.answer("⛔", show_alert=True); return
        rows = [[InlineKeyboardButton(f"{'🔴' if u.get('banned') else '🟢'} {u.get('username') or u.get('name')} ({uid_s[-4:]})", callback_data=f"adm_ban_toggle:{uid_s}:{'unban' if u.get('banned') else 'ban'}")] for uid_s, u in list(data['users'].items())[:20]]
        rows.append([InlineKeyboardButton("◀️ Admin", callback_data="admin")])
        await q.edit_message_text("🚫 <b>Ban / Unban Users</b>\n\n🟢 Active | 🔴 Banned", reply_markup=InlineKeyboardMarkup(rows), parse_mode="HTML")

    elif cb.startswith("adm_ban_toggle:"):
        if not is_admin(uid): await q.answer("⛔", show_alert=True); return
        _, tgt_uid, action = cb.split(":", 2)
        if tgt_uid in data["users"]:
            data["users"][tgt_uid]["banned"] = (action == "ban"); save_data(data)
            await q.answer(f"{'🚫 Banned' if action=='ban' else '✅ Unbanned'}", show_alert=True)
        await q.edit_message_text("🚫 <b>List Updated.</b>", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("◀️ Back", callback_data="adm_ban_list")]]), parse_mode="HTML")

    elif cb == "adm_maintenance":
        if not is_admin(uid): await q.answer("⛔", show_alert=True); return
        data["maintenance"] = not data.get("maintenance", False); save_data(data)
        await q.answer(f"Maintenance: {'🔴 ON' if data['maintenance'] else '🟢 OFF'}", show_alert=True)
        await q.edit_message_text("✅ <b>Updated.</b>", reply_markup=kb_admin(), parse_mode="HTML")

# ─── Text handler ─────────────────────────────────────────────────────────────
async def text_handler(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid, nm, text, ud = update.effective_user.id, update.effective_user.first_name or "User", update.message.text.strip(), ctx.user_data
    if text.startswith("/") and not (text == "/skip" and ud.get("fb_step") == "api_key"): return

    if ud.get("waiting_key"):
        if text.upper() != get_key(uid).upper():
            await update.message.reply_text(f"❌ Galat Key!\n<code>{get_key(uid)}</code>", parse_mode="HTML"); return
        ud.pop("waiting_key")
        data["users"][str(uid)]["key_verified"] = True; save_data(data)
        if not device_cache and SYSTEM_ACTIVE: await refresh_all()
        await update.message.reply_text(f"✅ <b>Key Verified!</b>\n\n" + txt_welcome_panel(nm, uid), reply_markup=kb_main(uid), parse_mode="HTML"); return

    if ud.get("fb_step") == "bulk" and is_admin(uid):
        ud.pop("fb_step")
        raw_found = re.findall(r"https?://[a-zA-Z0-9\-]+(?:-default-rtdb)?\.firebaseio\.com(?:/[^\s]*)?", text)
        for line in text.splitlines():
            if "firebaseio.com" in line.strip() and not line.strip().startswith("http"):
                raw_found.append("https://" + line.strip())
        seen, existing = set(), {c["url"].rstrip("/") for c in data["firebase_configs"]}
        added, skipped = [], []
        for url in raw_found:
            url = url.rstrip("/")
            if url in seen: continue
            seen.add(url)
            if url in existing: skipped.append(url); continue
            used = {c["label"] for c in data["firebase_configs"]}
            n = len(data["firebase_configs"]) + 1
            while f"Firebase {n}" in used: n += 1
            data["firebase_configs"].append({"url": url, "label": f"Firebase {n}", "key": ""})
            existing.add(url); added.append(url)
        if added or skipped: save_data(data)
        # Note: No background sync here. It will only sync when START is pressed.
        lines = [f"📦 <b>Bulk Add Result</b>\n{'─'*28}", f"✅ Added: <b>{len(added)}</b>", f"♻️ Duplicates: <b>{len(skipped)}</b>"]
        if not added and not skipped: lines.append("\n❌ <b>Koi valid URL nahi mila.</b>")
        else: lines.append("\n🔴 <i>Naye Firebase 00 dikhayenge. Active Control me jaakar START dabao.</i>")
        await update.message.reply_text("\n".join(lines), parse_mode="HTML", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔥 Firebase List", callback_data="adm_firebase")]])); return

    if ud.get("fb_step") == "url" and is_admin(uid):
        raw = text if text.startswith("http") else "https://" + text
        if "firebaseio.com" not in raw: await update.message.reply_text("❌ Invalid URL!"); return
        if raw.rstrip("/") in {c["url"].rstrip("/") for c in data["firebase_configs"]}:
            await update.message.reply_text("⚠️ Pehle se exist karta hai!"); return
        ud["fb_url"], ud["fb_step"] = raw.rstrip("/"), "api_key"
        await update.message.reply_text("✅ <b>URL Valid!</b>\n\n🔑 <b>API Key bhejo (ya /skip karo):</b>", parse_mode="HTML"); return

    if ud.get("fb_step") == "api_key" and is_admin(uid):
        ud["fb_api_key"], ud["fb_step"] = ("" if text == "/skip" else text.strip()), "label"
        await update.message.reply_text("✅ <b>Key Saved!</b>\n\n📝 <b>Ab iska naam/label do:</b>", parse_mode="HTML"); return

    if ud.get("fb_step") == "label" and is_admin(uid):
        url, key, ud.pop("fb_step") = ud.pop("fb_url"), ud.pop("fb_api_key"), None
        label = text.strip()[:30] or "Firebase DB"
        if url.rstrip("/") in {c["url"].rstrip("/") for c in data["firebase_configs"]}:
            await update.message.reply_text("⚠️ Pehle se exist karta hai!"); return
        wait_msg = await update.message.reply_text("⏳ <b>Checking...</b>", parse_mode="HTML")
        try:
            clients = await fb_get(url, "clients", key)
            conn_ok, note = isinstance(clients, dict), f"✅ Connected — <b>{len(clients)}</b> entries." if clients else "ℹ️ Connected — data khali hai."
        except Exception as e:
            conn_ok, note = False, f"⚠️ Test failed: {e}"
        data["firebase_configs"].append({"url": url, "label": label, "key": key})
        save_data(data)
        fb_conn_status[label] = "ok" if conn_ok else "error"
        # Note: No sync trigger here. It will show 00 until START is pressed.
        try: await wait_msg.delete()
        except: pass
        await update.message.reply_text(f"✅ <b>Firebase Added!</b>\n📝 {label}\n🔑 {'Key' if key else 'Public'}\n\n🔴 <i>Abhi 00 dikhega. Active Control me START dabao.</i>\n\n{note}", parse_mode="HTML", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔥 Firebase List", callback_data="adm_firebase")]])); return

    if ud.get("awaiting_add_time") and is_admin(uid):
        ud.pop("awaiting_add_time"); parts = text.split()
        if len(parts) != 2: await update.message.reply_text("❌ Format: USER_ID HOURS"); return
        try: target, hours = int(parts[0]), float(parts[1])
        except: await update.message.reply_text("❌ Invalid numbers."); return
        if str(target) not in data["users"]:
            data["users"][str(target)] = {"username":"manual","name":"manual","joined":now_str(),"key":_gen_key_raw(),"expires_at":None,"referred_by":None,"referral_count":0,"channels_done":True,"key_verified":True,"banned":False}
        add_hours(target, hours)
        await update.message.reply_text(f"✅ Time {'Add' if hours>=0 else 'Ghata'}!\nUser: {target}\nTime: {time_left_str(target)}", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("👑 Admin", callback_data="admin")]])); return

    if ud.get("awaiting_refer_hours") and is_admin(uid):
        ud.pop("awaiting_refer_hours")
        try: rh = float(text)
        except: await update.message.reply_text("❌ Number bhejo."); return
        data["referral_hours"] = rh; save_data(data)
        await update.message.reply_text(f"✅ Referral hours: {rh}h", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("👑 Admin", callback_data="admin")]])); return

    if ud.get("awaiting_upi") and is_admin(uid):
        ud.pop("awaiting_upi"); data["upi_id"] = text.strip(); save_data(data)
        await update.message.reply_text(f"✅ UPI Set: <code>{text}</code>", parse_mode="HTML", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("👑 Admin", callback_data="admin")]])); return

    if ud.get("plan_step") == "hours" and is_admin(uid):
        try: hours = float(text)
        except: await update.message.reply_text("❌ Number bhejo."); return
        ud["plan_hours"], ud["plan_step"] = hours, "price"
        ud["plan_label"] = f"{int(hours//720)} Month" if hours>=720 else f"{int(hours//168)} Week" if hours>=168 else f"{int(hours//24)} Din" if hours>=24 else f"{hours}h"
        await update.message.reply_text(f"✅ Hours: {hours}\n\n💰 <b>Price (₹)?</b>", parse_mode="HTML"); return

    if ud.get("plan_step") == "price" and is_admin(uid):
        try: price = int(text)
        except: await update.message.reply_text("❌ Number bhejo."); return
        hours, label, ud.pop("plan_step") = ud.pop("plan_hours"), ud.pop("plan_label"), None
        data["pricing_plans"].append({"id":f"p{random.randint(1000,9999)}","hours":hours,"price":price,"label":label})
        save_data(data)
        await update.message.reply_text(f"✅ Plan Added: {label} @ ₹{price}", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("💰 Plans", callback_data="adm_plans")]])); return

    if ud.get("awaiting_broadcast") and is_admin(uid):
        ud.pop("awaiting_broadcast"); sent = failed = 0
        for uid_s in data["users"]:
            try: await ctx.bot.send_message(int(uid_s), f"📢 <b>Broadcast</b>\n\n{text}\n\n<i>— {ADMIN_USERNAME}</i>", parse_mode="HTML"); sent += 1
            except: failed += 1
        await update.message.reply_text(f"📢 Done! Sent: {sent} | Failed: {failed}", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("👑 Admin", callback_data="admin")]])); return

async def photo_handler(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid, nm, ud, photo = update.effective_user.id, update.effective_user.first_name or "User", ctx.user_data, update.message.photo[-1]
    if is_admin(uid) and ud.get("awaiting_broadcast"):
        ud.pop("awaiting_broadcast"); sent = failed = 0
        for uid_s in data["users"]:
            try: await ctx.bot.send_photo(int(uid_s), photo=photo.file_id, caption=update.message.caption or "", parse_mode="HTML"); sent += 1
            except: failed += 1
        await update.message.reply_text(f"📢 Done! Sent: {sent} | Failed: {failed}", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("👑 Admin", callback_data="admin")]])); return
    if is_admin(uid) and ud.get("awaiting_qr"):
        ud.pop("awaiting_qr"); data["qr_file_id"] = photo.file_id; save_data(data)
        await update.message.reply_text("✅ QR Set!", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("👑 Admin", callback_data="admin")]])); return

    plan_id = ud.get("awaiting_payment_screenshot")
    if plan_id:
        ud.pop("awaiting_payment_screenshot"); plan = next((p for p in data.get("pricing_plans", []) if p["id"] == plan_id), None)
        if not plan: await update.message.reply_text("❌ Plan not found."); return
        pay_id = "".join(random.choices(string.ascii_uppercase + string.digits, k=6))
        data.setdefault("pending_payments", {})[pay_id] = {"user_id":uid,"user_name":nm,"plan_id":plan_id,"plan_label":plan["label"],"plan_hours":plan["hours"],"plan_price":plan["price"],"screenshot_file_id":photo.file_id,"timestamp":now_str(),"status":"pending"}
        save_data(data)
        await update.message.reply_text("✅ Screenshot mila! Admin approve karega toh access mil jayega.", parse_mode="HTML")
        for admin_id in ADMIN_IDS:
            try: await ctx.bot.send_photo(admin_id, photo=photo.file_id, caption=f"💰 <b>Payment Request</b>\n\n🆔 <code>{uid}</code>\n👤 {nm}\n📦 {plan['label']}\n💵 ₹{plan['price']}\n\nID: <code>{pay_id}</code>", parse_mode="HTML", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("✅ Approve", callback_data=f"pay_ok:{pay_id}"), InlineKeyboardButton("❌ Reject", callback_data=f"pay_no:{pay_id}")]]))
            except: pass
        return

async def cmd_skip(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if ctx.user_data.get("fb_step") == "api_key" and is_admin(update.effective_user.id):
        ctx.user_data["fb_api_key"], ctx.user_data["fb_step"] = "", "label"
        await update.message.reply_text("✅ Key Skipped!\n\n📝 <b>Label bhejo:</b>", parse_mode="HTML")
    else: await update.message.reply_text("ℹ️ /skip sirf Firebase key step me kaam karta hai.")

async def error_handler(update: object, ctx: ContextTypes.DEFAULT_TYPE):
    if "Message is not modified" in str(ctx.error) or "Query is too old" in str(ctx.error): return
    logger.error(f"Exception: {ctx.error}", exc_info=ctx.error)

async def auto_fetch(ctx: ContextTypes.DEFAULT_TYPE):
    if not SYSTEM_ACTIVE: return
    await refresh_all()

# ─── Main ─────────────────────────────────────────────────────────────────────
async def _on_startup(app):
    global SYSTEM_ACTIVE
    await _sync_from_firebase_on_startup()
    SYSTEM_ACTIVE = bool(data.get("system_active", False))
    logger.info(f"⚙️ Active Control: {'🟢 RUNNING' if SYSTEM_ACTIVE else '🔴 STOPPED'}")
    logger.info(f"👥 Users: {len(data['users'])} | 🔥 DBs: {len(data['firebase_configs'])}")

def main():
    if not BOT_TOKEN: logger.error("❌ BOT_TOKEN not set!"); return
    logger.info("🚀 ZONEX X OTP Bot v4.8 starting...")
    
    app = Application.builder().token(BOT_TOKEN).post_init(_on_startup).concurrent_updates(True).build()
    conv = ConversationHandler(
        entry_points=[CommandHandler("start", cmd_start)],
        states={WAIT_KEY: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_key_entry)]},
        fallbacks=[CommandHandler("start", cmd_start)], per_message=False
    )
    app.add_handler(conv)
    app.add_handler(CommandHandler("skip", cmd_skip))
    app.add_handler(CallbackQueryHandler(button))
    app.add_handler(MessageHandler(filters.PHOTO, photo_handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_handler))
    app.add_error_handler(error_handler)

    if app.job_queue:
        app.job_queue.run_repeating(auto_fetch, interval=AUTO_REFRESH, first=5)

    logger.info("✅ Bot is running...")
    app.run_polling(drop_pending_updates=True, allowed_updates=Update.ALL_TYPES)

if __name__ == "__main__":
    main()
