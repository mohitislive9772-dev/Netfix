
import os
import re
import sqlite3
import logging
import requests

from datetime import datetime
from urllib.parse import urlparse

from dotenv import load_dotenv
from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup
)
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters
)

# ================= CONFIG =================

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
PANEL_URL = "https://exora-rouge.vercel.app"

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("EXORA")

if not BOT_TOKEN or not ADMIN_ID:
    raise RuntimeError("BOT_TOKEN and ADMIN_ID are required")

# ================= DATABASE =================

conn = sqlite3.connect("exora.db", check_same_thread=False)
conn.row_factory = sqlite3.Row

conn.execute("""
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    username TEXT,
    created_at TEXT
)
""")

conn.execute("""
CREATE TABLE IF NOT EXISTS channels (
    username TEXT PRIMARY KEY
)
""")

conn.execute("""
CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER,
    url TEXT,
    account_type TEXT,
    created_at TEXT
)
""")

conn.commit()


# ================= HELPERS =================

def admin(user_id):
    return user_id == ADMIN_ID


def channels():
    rows = conn.execute(
        "SELECT username FROM channels"
    ).fetchall()
    return [row["username"] for row in rows]


def save_user(user):
    conn.execute("""
        INSERT OR IGNORE INTO users
        (user_id, username, created_at)
        VALUES (?, ?, ?)
    """, (
        user.id,
        user.username or user.first_name,
        datetime.now().isoformat()
    ))
    conn.commit()


def validate_url(url):
    try:
        parsed = urlparse(url.strip())

        if parsed.scheme != "https":
            return None

        host = (parsed.hostname or "").lower()

        # Firebase Realtime Database only
        if (
            host.endswith(".firebaseio.com")
            or host.endswith(".firebasedatabase.app")
        ):
            if parsed.username or parsed.password:
                return None
            return "firebase"

        # Only our own EXORA panel
        if host == "exora-rouge.vercel.app":
            if parsed.username or parsed.password:
                return None
            return "panel"

        return None

    except Exception:
        return None


async def membership_ok(context, user_id):
    for channel in channels():
        try:
            member = await context.bot.get_chat_member(
                chat_id=channel,
                user_id=user_id
            )

            if member.status not in (
                "creator",
                "administrator",
                "member"
            ):
                return False

        except Exception:
            logger.exception("Membership verification failed")
            return False

    return True


def join_keyboard():
    buttons = []

    for channel in channels():
        username = channel.lstrip("@")

        buttons.append([
            InlineKeyboardButton(
                "📢 Join Channel",
                url=f"https://t.me/{username}"
            )
        ])

    buttons.append([
        InlineKeyboardButton(
            "✅ Check Join",
            callback_data="check_join"
        )
    ])

    return InlineKeyboardMarkup(buttons)


async def require_join(update, context):
    user = update.effective_user

    if await membership_ok(context, user.id):
        return True

    keyboard = join_keyboard()

    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.message.reply_text(
            "🔒 Please join all required channels first.",
            reply_markup=keyboard
        )
    elif update.message:
        await update.message.reply_text(
            "🔒 EXORA ACCESS LOCKED\n\n"
            "Please join all required channels first.",
            reply_markup=keyboard
        )

    return False


# ================= START =================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):

    user = update.effective_user
    save_user(user)

    if not await require_join(update, context):
        return

    await update.message.reply_text(
        "🔥 WELCOME TO EXORA FIREBASE\n\n"
        "Send your authorized Firebase Database URL "
        "or EXORA Panel URL.\n\n"
        "Commands:\n"
        "/accounts - Saved accounts\n"
        "/stats - Your account statistics\n"
        "/help - Help"
    )


async def help_command(update, context):

    if not await require_join(update, context):
        return

    await update.message.reply_text(
        "🔥 EXORA HELP\n\n"
        "1. Send an authorized Firebase URL.\n"
        "2. Send your EXORA panel URL.\n"
        "3. Use /accounts to see saved accounts.\n"
        "4. Use /stats to see your saved account count.\n\n"
        "Only projects you own or are authorized to access."
    )


# ================= JOIN CHECK =================

async def check_join(update, context):

    query = update.callback_query

    await query.answer()

    if await membership_ok(context, query.from_user.id):

        await query.edit_message_text(
            "✅ JOIN VERIFIED!\n\n"
            "Welcome to EXORA FIREBASE.\n"
            "Now send your authorized Firebase URL."
        )

    else:

        await query.answer(
            "❌ Please join all required channels.",
            show_alert=True
        )


# ================= URL HANDLER =================

def firebase_public_stats(url):

    # Read only the documented public_stats node.
    # Never download or enumerate the whole database.

    endpoint = url.rstrip("/") + "/public_stats.json"

    response = requests.get(
        endpoint,
        timeout=10
    )

    if response.status_code != 200:
        return None, response.status_code

    data = response.json()

    if not isinstance(data, dict):
        return None, response.status_code

    try:
        online = int(data.get("online", 0))
        offline = int(data.get("offline", 0))
        total = int(data.get("total", online + offline))

        if min(online, offline, total) < 0:
            return None, response.status_code

        return {
            "online": online,
            "offline": offline,
            "total": total
        }, response.status_code

    except (ValueError, TypeError):
        return None, response.status_code


async def handle_url(update, context):

    if not await require_join(update, context):
        return

    user_id = update.effective_user.id
    url = update.message.text.strip()

    if len(url) > 2000:
        await update.message.reply_text("❌ URL is too long.")
        return

    account_type = validate_url(url)

    if not account_type:
        await update.message.reply_text(
            "❌ Invalid URL.\n\n"
            "Send a valid HTTPS Firebase Realtime Database URL "
            "or your EXORA panel URL."
        )
        return

    await update.message.reply_text(
        "⏳ Processing your account..."
    )

    # Save account
    cursor = conn.execute("""
        INSERT INTO accounts
        (user_id, url, account_type, created_at)
        VALUES (?, ?, ?, ?)
    """, (
        user_id,
        url,
        account_type,
        datetime.now().isoformat()
    ))

    conn.commit()

    account_id = cursor.lastrowid

    if account_type == "panel":

        await update.message.reply_text(
            "✅ EXORA PANEL SAVED!\n\n"
            f"Account ID: {account_id}\n"
            f"Panel: {url}\n\n"
            "This panel URL is saved. Its private data "
            "is not automatically extracted."
        )

        return

    try:
        stats, code = await __import__("asyncio").to_thread(
            firebase_public_stats,
            url
        )

        if stats is None:
            await update.message.reply_text(
                "⚠️ Firebase URL saved.\n\n"
                f"HTTP Status: {code}\n"
                "Public statistics unavailable.\n"
                "Configure the public_stats node in your own "
                "Firebase project."
            )
            return

        await update.message.reply_text(
            "🔥 EXORA FIREBASE REPORT\n\n"
            "🟢 Firebase: Connected\n\n"
            f"🟢 Online: {stats['online']}\n"
            f"🔴 Offline: {stats['offline']}\n"
            f"👥 Total: {stats['total']}\n\n"
            f"Account ID: {account_id}\n"
            f"🔗 Panel: {PANEL_URL}"
        )

    except requests.RequestException:
        await update.message.reply_text(
            "⚠️ Account saved, but Firebase could not be reached."
        )


# ================= USER ACCOUNTS =================

async def accounts(update, context):

    if not await require_join(update, context):
        return

    rows = conn.execute("""
        SELECT * FROM accounts
        WHERE user_id = ?
        ORDER BY id DESC
    """, (update.effective_user.id,)).fetchall()

    if not rows:
        await update.message.reply_text(
            "No saved accounts found."
        )
        return

    message = "📂 YOUR EXORA ACCOUNTS\n\n"

    for row in rows:
        message += (
            f"ID: {row['id']}\n"
            f"Type: {row['account_type']}\n"
            f"URL: {row['url']}\n\n"
        )

    await update.message.reply_text(message)


async def stats_command(update, context):

    if not await require_join(update, context):
        return

    row = conn.execute("""
        SELECT COUNT(*) AS total
        FROM accounts WHERE user_id = ?
    """, (update.effective_user.id,)).fetchone()

    await update.message.reply_text(
        "📊 YOUR STATISTICS\n\n"
        f"Total Saved Accounts: {row['total']}"
    )


# ================= ADMIN PANEL =================

async def admin_panel(update, context):

    if not admin(update.effective_user.id):
        await update.message.reply_text("❌ Admin only.")
        return

    keyboard = [
        [
            InlineKeyboardButton(
                "➕ Add Channel",
                callback_data="admin_add"
            )
        ],
        [
            InlineKeyboardButton(
                "➖ Remove Channel",
                callback_data="admin_remove"
            )
        ],
        [
            InlineKeyboardButton(
                "📢 Channel List",
                callback_data="admin_channels"
            )
        ],
        [
            InlineKeyboardButton(
                "👥 Users Count",
                callback_data="admin_users"
            )
        ],
        [
            InlineKeyboardButton(
                "📂 Accounts Count",
                callback_data="admin_accounts"
            )
        ]
    ]

    await update.message.reply_text(
        "🔑 EXORA ADMIN PANEL\n\n"
        "Manage Force Join Channels and Users.",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )


async def admin_buttons(update, context):

    query = update.callback_query
    await query.answer()

    if not admin(query.from_user.id):
        await query.message.reply_text("❌ Admin only.")
        return

    action = query.data

    if action == "admin_add":
        context.user_data["admin_action"] = "add"
        await query.message.reply_text(
            "Send channel username:\n\n"
            "Example: @your_channel"
        )

    elif action == "admin_remove":
        context.user_data["admin_action"] = "remove"
        await query.message.reply_text(
            "Send channel username to remove."
        )

    elif action == "admin_channels":

        items = channels()

        await query.message.reply_text(
            "📢 REQUIRED CHANNELS\n\n" +
            ("\n".join(items) if items else "No channels added.")
        )

    elif action == "admin_users":

        count = conn.execute(
            "SELECT COUNT(*) FROM users"
        ).fetchone()[0]

        await query.message.reply_text(
            f"👥 Total Users: {count}"
        )

    elif action == "admin_accounts":

        count = conn.execute(
            "SELECT COUNT(*) FROM accounts"
        ).fetchone()[0]

        await query.message.reply_text(
            f"📂 Total Accounts: {count}"
        )


async def admin_text(update, context):

    if not admin(update.effective_user.id):
        return

    action = context.user_data.get("admin_action")

    if not action:
        return

    username = update.message.text.strip()

    if not re.fullmatch(r"@[A-Za-z0-9_]{5,32}", username):
        await update.message.reply_text(
            "❌ Invalid channel username."
        )
        return

    if action == "add":

        try:
            chat = await context.bot.get_chat(username)

            if chat.type != "channel":
                await update.message.reply_text(
                    "❌ This is not a channel."
                )
                return

            bot_member = await context.bot.get_chat_member(
                chat.id,
                context.bot.id
            )

            if bot_member.status not in ("administrator", "creator"):
                await update.message.reply_text(
                    "❌ Make the bot an administrator in this channel first."
                )
                return

            conn.execute(
                "INSERT OR IGNORE INTO channels VALUES (?)",
                (username,)
            )
            conn.commit()

            await update.message.reply_text(
                f"✅ Channel added: {username}"
            )

        except Exception:
            await update.message.reply_text(
                "❌ Cannot access channel. Check username and bot permissions."
            )

    elif action == "remove":

        conn.execute(
            "DELETE FROM channels WHERE username = ?",
            (username,)
        )
        conn.commit()

        await update.message.reply_text(
            f"✅ Channel removed: {username}"
        )

    context.user_data.pop("admin_action", None)


# ================= RUN BOT =================

def main():

    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("accounts", accounts))
    app.add_handler(CommandHandler("stats", stats_command))
    app.add_handler(CommandHandler("admin", admin_panel))

    app.add_handler(
        CallbackQueryHandler(
            check_join,
            pattern="^check_join$"
        )
    )

    app.add_handler(
        CallbackQueryHandler(
            admin_buttons,
            pattern="^admin_"
        )
    )

    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            admin_text,
            block=False
        )
    )

    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            handle_url
        )
    )

    print("🔥 EXORA FIREBASE BOT STARTED")

    app.run_polling()


if __name__ == "__main__":
    main()

