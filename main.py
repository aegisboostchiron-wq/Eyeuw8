"""
Telegram Archive Bot — single-file MVP.

Requirements:
    pip install aiogram telethon

IMPORTANT:
- Fill BOT_TOKEN, API_ID, API_HASH and OWNER_ID below.
- The bot itself can manage users, Premium, admin panel, mute, help, ping and info.
- The MTProto client is included for message caching/edit/delete observation where Telegram
  exposes those updates to the logged-in user account.
- Respect Telegram's Terms, privacy rules, and applicable law. This file does not attempt
  to bypass Telegram protections around view-once/self-destructing media.
"""

import asyncio
import logging
import os
import sqlite3
import time
from datetime import datetime, timedelta, timezone

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
)

from telethon import TelegramClient, events
from telethon.errors import FloodWaitError


# =========================
# CONFIG
# =========================

BOT_TOKEN = "PUT_BOT_TOKEN_HERE"
API_ID = 12345678
API_HASH = "PUT_API_HASH_HERE"
OWNER_ID = 123456789

DB_FILE = "bot.db"
SESSION_FILE = "user_session"
ARCHIVE_CHAT_ID = 0  # Optional: set to a private Telegram chat/channel ID for archive copies.

NORMAL_SPAM_LIMIT = 50
PREMIUM_SPAM_LIMIT = 100


# =========================
# LOGGING
# =========================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s"
)
log = logging.getLogger("archive-bot")


# =========================
# DATABASE
# =========================

db = sqlite3.connect(DB_FILE, check_same_thread=False)
db.row_factory = sqlite3.Row
db.execute("PRAGMA journal_mode=WAL")


def db_init():
    db.executescript("""
    CREATE TABLE IF NOT EXISTS users (
        telegram_id INTEGER PRIMARY KEY,
        username TEXT,
        first_name TEXT,
        is_admin INTEGER DEFAULT 0,
        is_banned INTEGER DEFAULT 0,
        premium_until TEXT,
        created_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        chat_id INTEGER NOT NULL,
        message_id INTEGER NOT NULL,
        sender_id INTEGER,
        sender_username TEXT,
        content TEXT,
        media_type TEXT,
        created_at TEXT NOT NULL,
        deleted_at TEXT,
        UNIQUE(chat_id, message_id)
    );

    CREATE TABLE IF NOT EXISTS edits (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        chat_id INTEGER NOT NULL,
        message_id INTEGER NOT NULL,
        sender_id INTEGER,
        old_content TEXT,
        new_content TEXT,
        edited_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS mutes (
        chat_id INTEGER PRIMARY KEY,
        enabled INTEGER DEFAULT 0,
        updated_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS bans (
        telegram_id INTEGER PRIMARY KEY,
        reason TEXT,
        issued_by INTEGER,
        created_at TEXT NOT NULL
    );
    """)
    db.commit()


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def ensure_user(user_id: int, username=None, first_name=None):
    row = db.execute(
        "SELECT telegram_id FROM users WHERE telegram_id=?",
        (user_id,)
    ).fetchone()

    if row:
        db.execute(
            "UPDATE users SET username=?, first_name=? WHERE telegram_id=?",
            (username, first_name, user_id)
        )
    else:
        db.execute(
            """INSERT INTO users
               (telegram_id, username, first_name, created_at)
               VALUES (?, ?, ?, ?)""",
            (user_id, username, first_name, now_iso())
        )
    db.commit()


def get_user(user_id: int):
    return db.execute(
        "SELECT * FROM users WHERE telegram_id=?",
        (user_id,)
    ).fetchone()


def is_owner(user_id: int):
    return user_id == OWNER_ID


def is_admin(user_id: int):
    if is_owner(user_id):
        return True
    row = get_user(user_id)
    return bool(row and row["is_admin"])


def is_banned(user_id: int):
    row = get_user(user_id)
    return bool(row and row["is_banned"])


def premium_active(user_id: int):
    row = get_user(user_id)
    if not row or not row["premium_until"]:
        return False

    try:
        return datetime.fromisoformat(row["premium_until"]) > datetime.now(timezone.utc)
    except Exception:
        return False


def premium_until(user_id: int):
    row = get_user(user_id)
    return row["premium_until"] if row else None


def set_premium(user_id: int, days: int):
    ensure_user(user_id)
    current = premium_until(user_id)

    if current:
        try:
            base = datetime.fromisoformat(current)
            if base < datetime.now(timezone.utc):
                base = datetime.now(timezone.utc)
        except Exception:
            base = datetime.now(timezone.utc)
    else:
        base = datetime.now(timezone.utc)

    expires = base + timedelta(days=days)

    db.execute(
        "UPDATE users SET premium_until=? WHERE telegram_id=?",
        (expires.isoformat(), user_id)
    )
    db.commit()
    return expires


def remove_premium(user_id: int):
    db.execute(
        "UPDATE users SET premium_until=NULL WHERE telegram_id=?",
        (user_id,)
    )
    db.commit()


def set_admin(user_id: int, value: bool):
    ensure_user(user_id)
    db.execute(
        "UPDATE users SET is_admin=? WHERE telegram_id=?",
        (1 if value else 0, user_id)
    )
    db.commit()


def set_ban(user_id: int, value: bool, reason="", issued_by=0):
    ensure_user(user_id)
    db.execute(
        "UPDATE users SET is_banned=? WHERE telegram_id=?",
        (1 if value else 0, user_id)
    )

    if value:
        db.execute(
            """INSERT OR REPLACE INTO bans
               (telegram_id, reason, issued_by, created_at)
               VALUES (?, ?, ?, ?)""",
            (user_id, reason, issued_by, now_iso())
        )
    else:
        db.execute("DELETE FROM bans WHERE telegram_id=?", (user_id,))

    db.commit()


def save_message(
    chat_id,
    message_id,
    sender_id,
    sender_username,
    content,
    media_type=None
):
    db.execute(
        """INSERT OR IGNORE INTO messages
           (chat_id, message_id, sender_id, sender_username, content,
            media_type, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (
            chat_id,
            message_id,
            sender_id,
            sender_username,
            content,
            media_type,
            now_iso()
        )
    )
    db.commit()


def get_saved_message(chat_id, message_id):
    return db.execute(
        """SELECT * FROM messages
           WHERE chat_id=? AND message_id=?""",
        (chat_id, message_id)
    ).fetchone()


def mark_deleted(chat_id, message_id):
    db.execute(
        """UPDATE messages
           SET deleted_at=?
           WHERE chat_id=? AND message_id=?""",
        (now_iso(), chat_id, message_id)
    )
    db.commit()


def save_edit(chat_id, message_id, sender_id, old_content, new_content):
    db.execute(
        """INSERT INTO edits
           (chat_id, message_id, sender_id, old_content, new_content, edited_at)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (
            chat_id,
            message_id,
            sender_id,
            old_content,
            new_content,
            now_iso()
        )
    )
    db.commit()


def set_mute(chat_id, enabled):
    db.execute(
        """INSERT OR REPLACE INTO mutes(chat_id, enabled, updated_at)
           VALUES (?, ?, ?)""",
        (chat_id, 1 if enabled else 0, now_iso())
    )
    db.commit()


def mute_enabled(chat_id):
    row = db.execute(
        "SELECT enabled FROM mutes WHERE chat_id=?",
        (chat_id,)
    ).fetchone()
    return bool(row and row["enabled"])


# =========================
# BOT UI
# =========================

def main_menu():
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="📦 Мой архив", callback_data="archive"),
            InlineKeyboardButton(text="👤 Профиль", callback_data="profile"),
        ],
        [
            InlineKeyboardButton(text="📖 Гайд", callback_data="guide"),
            InlineKeyboardButton(text="📋 Команды", callback_data="commands"),
        ],
        [
            InlineKeyboardButton(text="💎 Premium", callback_data="premium"),
            InlineKeyboardButton(text="⚙️ Настройки", callback_data="settings"),
        ],
    ])


def admin_menu():
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="📊 Статистика", callback_data="admin_stats"),
            InlineKeyboardButton(text="👥 Пользователи", callback_data="admin_users"),
        ],
        [
            InlineKeyboardButton(text="💎 Premium", callback_data="admin_premium"),
            InlineKeyboardButton(text="🚫 Бан", callback_data="admin_ban"),
        ],
        [
            InlineKeyboardButton(text="👑 Админ", callback_data="admin_admin"),
        ],
    ])


# =========================
# BOT
# =========================

bot = Bot(BOT_TOKEN)
dp = Dispatcher()


async def reject_if_banned(message: Message):
    if message.from_user and is_banned(message.from_user.id):
        await message.answer("🚫 Вы заблокированы в боте.")
        return True
    return False


@dp.message(CommandStart())
async def start(message: Message):
    if await reject_if_banned(message):
        return

    user = message.from_user
    ensure_user(user.id, user.username, user.first_name)

    status = "💎 Premium" if premium_active(user.id) else "👤 Обычный"

    await message.answer(
        f"🛡️ <b>Archive Bot</b>\n\n"
        f"Добро пожаловать, <b>{user.first_name or 'пользователь'}</b>!\n\n"
        f"Статус: {status}\n\n"
        f"Бот предоставляет архив сообщений, команды управления "
        f"и дополнительные функции.",
        reply_markup=main_menu()
    )


@dp.callback_query(F.data == "commands")
async def cb_commands(call: CallbackQuery):
    await call.answer()
    await call.message.edit_text(
        "<b>📋 КОМАНДЫ</b>\n\n"
        "<code>.spam N текст</code> — повторяет текст N раз.\n"
        "Лимит: 50 обычный / 100 Premium.\n\n"
        "<code>.help</code> — список команд.\n"
        "<code>.ping</code> — проверка работы.\n"
        "<code>.info</code> — информация о собеседнике.\n"
        "<code>.mute</code> — включить mute.\n"
        "<code>.unmute</code> — выключить mute.\n"
        "<code>/start</code> — главное меню.",
        reply_markup=main_menu()
    )


@dp.callback_query(F.data == "guide")
async def cb_guide(call: CallbackQuery):
    await call.answer()
    await call.message.edit_text(
        "<b>📖 ГАЙД</b>\n\n"
        "📦 <b>Архив</b> — сохраняет доступные сообщения и "
        "версии изменённых сообщений.\n\n"
        "✏️ <b>Изменения</b> — показывается старая и новая версия.\n\n"
        "🗑️ <b>Удаления</b> — сохраняется последняя известная версия "
        "сообщения, если она была доступна клиенту.\n\n"
        "💎 <b>Premium</b> — расширенный лимит .spam.\n\n"
        "🔇 <b>Mute</b> — включает режим удаления сообщений "
        "в поддерживаемом сценарии.\n\n"
        "⚠️ Доступность архивирования зависит от возможностей "
        "Telegram API и прав подключённого клиента.",
        reply_markup=main_menu()
    )


@dp.callback_query(F.data == "profile")
async def cb_profile(call: CallbackQuery):
    await call.answer()
    u = get_user(call.from_user.id)

    premium = "💎 Premium" if premium_active(call.from_user.id) else "👤 Обычный"
    admin = "👑 Да" if is_admin(call.from_user.id) else "Нет"

    await call.message.edit_text(
        f"<b>👤 ПРОФИЛЬ</b>\n\n"
        f"ID: <code>{call.from_user.id}</code>\n"
        f"Username: @{call.from_user.username or 'нет'}\n"
        f"Статус: {premium}\n"
        f"Админ: {admin}\n"
        f"Premium до: {u['premium_until'] if u and u['premium_until'] else '—'}",
        reply_markup=main_menu()
    )


@dp.callback_query(F.data == "premium")
async def cb_premium(call: CallbackQuery):
    await call.answer()
    u = get_user(call.from_user.id)

    await call.message.edit_text(
        "<b>💎 PREMIUM</b>\n\n"
        "Premium увеличивает лимит команды <code>.spam</code> "
        "с 50 до 100.\n\n"
        f"Ваш статус: {'активен' if premium_active(call.from_user.id) else 'не активен'}\n"
        f"До: {u['premium_until'] if u and u['premium_until'] else '—'}\n\n"
        "Покупку можно подключить отдельно.",
        reply_markup=main_menu()
    )


@dp.callback_query(F.data == "archive")
async def cb_archive(call: CallbackQuery):
    await call.answer()
    row = db.execute(
        "SELECT COUNT(*) AS c FROM messages WHERE sender_id=?",
        (call.from_user.id,)
    ).fetchone()

    await call.message.edit_text(
        f"<b>📦 МОЙ АРХИВ</b>\n\n"
        f"Сохранённых сообщений, связанных с вашим ID: <b>{row['c']}</b>\n\n"
        "Для полноценного просмотра архива можно добавить пагинацию "
        "и поиск по сообщениям.",
        reply_markup=main_menu()
    )


@dp.callback_query(F.data == "settings")
async def cb_settings(call: CallbackQuery):
    await call.answer()
    await call.message.edit_text(
        "<b>⚙️ НАСТРОЙКИ</b>\n\n"
        "Здесь можно разместить настройки уведомлений, "
        "архива и других функций.",
        reply_markup=main_menu()
    )


@dp.message(Command("help"))
async def help_cmd(message: Message):
    if await reject_if_banned(message):
        return

    await message.answer(
        "<b>📋 КОМАНДЫ</b>\n\n"
        "<code>.spam N текст</code>\n"
        "Повторяет текст N раз.\n"
        "Обычный: до 50. Premium: до 100.\n\n"
        "<code>.help</code> — список команд.\n"
        "<code>.ping</code> — проверка работы.\n"
        "<code>.info</code> — информация о собеседнике.\n"
        "<code>.mute</code> — включить mute.\n"
        "<code>.unmute</code> — выключить mute."
    )


@dp.message(Command("ping"))
async def ping_cmd(message: Message):
    if await reject_if_banned(message):
        return

    started = time.perf_counter()
    msg = await message.answer("🏓 Проверяю...")
    ms = round((time.perf_counter() - started) * 1000)

    await msg.edit_text(
        f"🏓 <b>Pong!</b>\n\n"
        f"Bot: 🟢 Online\n"
        f"Latency: <b>{ms} ms</b>"
    )


@dp.message(F.text.regexp(r"^\.spam\s+\d+\s+.+"))
async def spam_cmd(message: Message):
    if await reject_if_banned(message):
        return

    parts = message.text.split(maxsplit=2)
    try:
        count = int(parts[1])
    except Exception:
        await message.answer("❌ Формат: <code>.spam N текст</code>")
        return

    text = parts[2].strip()
    limit = PREMIUM_SPAM_LIMIT if premium_active(message.from_user.id) else NORMAL_SPAM_LIMIT

    if count < 1:
        await message.answer("❌ Количество должно быть больше 0.")
        return

    if count > limit:
        await message.answer(
            f"❌ Ваш лимит: <b>{limit}</b>.\n"
            f"Ваш статус: {'💎 Premium' if premium_active(message.from_user.id) else '👤 Обычный'}"
        )
        return

    # Safety/rate-limit: sequential sending with a tiny delay.
    # Telegram may still return FloodWait for aggressive usage.
    for _ in range(count):
        try:
            await message.answer(text)
            await asyncio.sleep(0.15)
        except Exception as e:
            log.warning("Spam stopped: %s", e)
            break


@dp.message(F.text == ".mute")
async def mute_cmd(message: Message):
    if await reject_if_banned(message):
        return

    if not message.chat or message.chat.type == "private":
        await message.answer("ℹ️ Mute предназначен для групп/чатов.")
        return

    if not is_admin(message.from_user.id):
        await message.answer("🚫 Только администратор может включить mute.")
        return

    set_mute(message.chat.id, True)
    await message.answer("🔇 <b>MUTE ENABLED</b>")


@dp.message(F.text == ".unmute")
async def unmute_cmd(message: Message):
    if await reject_if_banned(message):
        return

    if not message.chat or message.chat.type == "private":
        await message.answer("ℹ️ Mute предназначен для групп/чатов.")
        return

    if not is_admin(message.from_user.id):
        await message.answer("🚫 Только администратор может выключить mute.")
        return

    set_mute(message.chat.id, False)
    await message.answer("🔊 <b>MUTE DISABLED</b>")


@dp.message(F.text == ".info")
async def info_cmd(message: Message):
    if await reject_if_banned(message):
        return

    target = None

    if message.reply_to_message and message.reply_to_message.from_user:
        target = message.reply_to_message.from_user
    elif message.chat and message.chat.type == "private":
        target = message.chat

    if not target:
        await message.answer(
            "ℹ️ Используй <code>.info</code> ответом на сообщение пользователя."
        )
        return

    await message.answer(
        "<b>👤 ИНФОРМАЦИЯ</b>\n\n"
        f"Username: @{target.username if target.username else 'нет'}\n"
        f"Telegram ID: <code>{target.id}</code>\n"
        f"Имя: {target.first_name or '—'}"
    )


# =========================
# ADMIN
# =========================

@dp.message(Command("admin"))
async def admin_cmd(message: Message):
    if not is_admin(message.from_user.id):
        await message.answer("🚫 Нет доступа.")
        return

    await message.answer(
        "<b>⚙️ АДМИН-ПАНЕЛЬ</b>",
        reply_markup=admin_menu()
    )


@dp.callback_query(F.data.startswith("admin_"))
async def admin_callbacks(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("Нет доступа.", show_alert=True)
        return

    action = call.data
    await call.answer()

    if action == "admin_stats":
        total = db.execute("SELECT COUNT(*) c FROM users").fetchone()["c"]
        premium = db.execute(
            "SELECT COUNT(*) c FROM users WHERE premium_until IS NOT NULL"
        ).fetchone()["c"]
        banned = db.execute(
            "SELECT COUNT(*) c FROM users WHERE is_banned=1"
        ).fetchone()["c"]
        admins = db.execute(
            "SELECT COUNT(*) c FROM users WHERE is_admin=1"
        ).fetchone()["c"]

        await call.message.edit_text(
            "<b>📊 СТАТИСТИКА</b>\n\n"
            f"👥 Пользователей: <b>{total}</b>\n"
            f"💎 Premium записей: <b>{premium}</b>\n"
            f"🚫 Бан: <b>{banned}</b>\n"
            f"👑 Админов: <b>{admins}</b>",
            reply_markup=admin_menu()
        )

    elif action == "admin_users":
        total = db.execute("SELECT COUNT(*) c FROM users").fetchone()["c"]
        await call.message.edit_text(
            f"<b>👥 ПОЛЬЗОВАТЕЛИ</b>\n\n"
            f"Всего: <b>{total}</b>\n\n"
            "Для управления пользователем используй команды:\n"
            "<code>/givepremium ID DAYS</code>\n"
            "<code>/removepremium ID</code>\n"
            "<code>/ban ID причина</code>\n"
            "<code>/unban ID</code>\n"
            "<code>/makeadmin ID</code>\n"
            "<code>/removeadmin ID</code>",
            reply_markup=admin_menu()
        )

    elif action == "admin_premium":
        await call.message.edit_text(
            "<b>💎 PREMIUM</b>\n\n"
            "<code>/givepremium ID DAYS</code>\n"
            "DAYS: от 1 до 30.\n\n"
            "<code>/removepremium ID</code>",
            reply_markup=admin_menu()
        )

    elif action == "admin_ban":
        await call.message.edit_text(
            "<b>🚫 БАН</b>\n\n"
            "<code>/ban ID причина</code>\n"
            "<code>/unban ID</code>",
            reply_markup=admin_menu()
        )

    elif action == "admin_admin":
        if not is_owner(call.from_user.id):
            await call.message.edit_text(
                "🚫 Только владелец может управлять администраторами.",
                reply_markup=admin_menu()
            )
            return

        await call.message.edit_text(
            "<b>👑 АДМИНИСТРАТОРЫ</b>\n\n"
            "<code>/makeadmin ID</code>\n"
            "<code>/removeadmin ID</code>",
            reply_markup=admin_menu()
        )


@dp.message(Command("givepremium"))
async def give_premium_cmd(message: Message):
    if not is_admin(message.from_user.id):
        return

    parts = message.text.split()
    if len(parts) != 3:
        await message.answer("Формат: <code>/givepremium ID DAYS</code>")
        return

    try:
        user_id = int(parts[1])
        days = int(parts[2])
    except ValueError:
        await message.answer("❌ ID и DAYS должны быть числами.")
        return

    if not 1 <= days <= 30:
        await message.answer("❌ Срок должен быть от 1 до 30 дней.")
        return

    expires = set_premium(user_id, days)
    await message.answer(
        f"💎 Premium выдан пользователю <code>{user_id}</code>\n"
        f"Срок: <b>{days} дней</b>\n"
        f"До: <code>{expires.isoformat()}</code>"
    )


@dp.message(Command("removepremium"))
async def remove_premium_cmd(message: Message):
    if not is_admin(message.from_user.id):
        return

    parts = message.text.split()
    if len(parts) != 2:
        await message.answer("Формат: <code>/removepremium ID</code>")
        return

    try:
        user_id = int(parts[1])
    except ValueError:
        await message.answer("❌ Неверный ID.")
        return

    remove_premium(user_id)
    await message.answer(f"✅ Premium снят с <code>{user_id}</code>.")


@dp.message(Command("ban"))
async def ban_cmd(message: Message):
    if not is_admin(message.from_user.id):
        return

    parts = message.text.split(maxsplit=2)
    if len(parts) < 2:
        await message.answer("Формат: <code>/ban ID причина</code>")
        return

    try:
        user_id = int(parts[1])
    except ValueError:
        await message.answer("❌ Неверный ID.")
        return

    reason = parts[2] if len(parts) == 3 else "Не указана"
    set_ban(user_id, True, reason, message.from_user.id)
    await message.answer(
        f"🚫 Пользователь <code>{user_id}</code> заблокирован.\n"
        f"Причина: {reason}"
    )


@dp.message(Command("unban"))
async def unban_cmd(message: Message):
    if not is_admin(message.from_user.id):
        return

    parts = message.text.split()
    if len(parts) != 2:
        await message.answer("Формат: <code>/unban ID</code>")
        return

    try:
        user_id = int(parts[1])
    except ValueError:
        await message.answer("❌ Неверный ID.")
        return

    set_ban(user_id, False)
    await message.answer(f"✅ Пользователь <code>{user_id}</code> разблокирован.")


@dp.message(Command("makeadmin"))
async def make_admin_cmd(message: Message):
    if not is_owner(message.from_user.id):
        await message.answer("🚫 Только владелец.")
        return

    parts = message.text.split()
    if len(parts) != 2:
        await message.answer("Формат: <code>/makeadmin ID</code>")
        return

    try:
        user_id = int(parts[1])
    except ValueError:
        await message.answer("❌ Неверный ID.")
        return

    set_admin(user_id, True)
    await message.answer(f"👑 Пользователь <code>{user_id}</code> теперь администратор.")


@dp.message(Command("removeadmin"))
async def remove_admin_cmd(message: Message):
    if not is_owner(message.from_user.id):
        await message.answer("🚫 Только владелец.")
        return

    parts = message.text.split()
    if len(parts) != 2:
        await message.answer("Формат: <code>/removeadmin ID</code>")
        return

    try:
        user_id = int(parts[1])
    except ValueError:
        await message.answer("❌ Неверный ID.")
        return

    if user_id == OWNER_ID:
        await message.answer("❌ Нельзя снять права владельца.")
        return

    set_admin(user_id, False)
    await message.answer(f"✅ Права администратора сняты с <code>{user_id}</code>.")


# =========================
# BOT MESSAGE ARCHIVER
# =========================

@dp.message()
async def bot_message_handler(message: Message):
    if message.from_user:
        ensure_user(
            message.from_user.id,
            message.from_user.username,
            message.from_user.first_name
        )

    # Mute in groups: delete messages from users other than admins.
    if (
        message.chat
        and message.chat.type in ("group", "supergroup")
        and mute_enabled(message.chat.id)
        and message.from_user
        and not is_admin(message.from_user.id)
    ):
        try:
            await message.delete()
        except Exception:
            pass


# =========================
# MTProto USER CLIENT
# =========================

tg_client = TelegramClient(SESSION_FILE, API_ID, API_HASH)

# In-memory cache of latest known message contents.
# The SQLite copy is the durable archive.
message_cache = {}


def telethon_message_text(event):
    text = getattr(event, "raw_text", None)
    if text:
        return text

    message = getattr(event, "message", None)
    if message and getattr(message, "message", None):
        return message.message

    return ""


def media_kind(message):
    if not message or not getattr(message, "media", None):
        return None

    name = type(message.media).__name__.lower()

    if "photo" in name:
        return "photo"
    if "document" in name:
        return "document"
    if "video" in name:
        return "video"

    return name


@tg_client.on(events.NewMessage())
async def mtproto_new_message(event):
    try:
        msg = event.message
        sender = await event.get_sender()

        sender_id = getattr(sender, "id", None)
        username = getattr(sender, "username", None)

        text = telethon_message_text(event)
        mtype = media_kind(msg)

        save_message(
            chat_id=event.chat_id,
            message_id=msg.id,
            sender_id=sender_id,
            sender_username=username,
            content=text,
            media_type=mtype
        )

        message_cache[(event.chat_id, msg.id)] = text

        # Optional archive copy to a private Telegram chat.
        if ARCHIVE_CHAT_ID:
            try:
                await tg_client.forward_messages(
                    ARCHIVE_CHAT_ID,
                    msg
                )
            except Exception as e:
                log.warning("Archive forward failed: %s", e)

    except Exception:
        log.exception("New message handler error")


@tg_client.on(events.MessageEdited())
async def mtproto_edited_message(event):
    try:
        msg = event.message
        key = (event.chat_id, msg.id)

        old = message_cache.get(key)

        if old is None:
            saved = get_saved_message(event.chat_id, msg.id)
            old = saved["content"] if saved else ""

        new = msg.message or ""

        if old != new:
            sender = await event.get_sender()
            sender_id = getattr(sender, "id", None)

            save_edit(
                event.chat_id,
                msg.id,
                sender_id,
                old,
                new
            )

            db.execute(
                """UPDATE messages
                   SET content=?
                   WHERE chat_id=? AND message_id=?""",
                (new, event.chat_id, msg.id)
            )
            db.commit()

            message_cache[key] = new

            if ARCHIVE_CHAT_ID:
                try:
                    await tg_client.send_message(
                        ARCHIVE_CHAT_ID,
                        "✏️ MESSAGE EDITED\n\n"
                        f"Chat: {event.chat_id}\n"
                        f"Message ID: {msg.id}\n\n"
                        f"BEFORE:\n{old or '[empty]'}\n\n"
                        f"AFTER:\n{new or '[empty]'}"
                    )
                except Exception:
                    pass

    except Exception:
        log.exception("Edited message handler error")


@tg_client.on(events.MessageDeleted())
async def mtproto_deleted_message(event):
    try:
        for message_id in event.deleted_ids:
            saved = get_saved_message(event.chat_id, message_id)

            if saved:
                mark_deleted(event.chat_id, message_id)

                if ARCHIVE_CHAT_ID:
                    try:
                        await tg_client.send_message(
                            ARCHIVE_CHAT_ID,
                            "🗑️ MESSAGE DELETED\n\n"
                            f"Chat: {event.chat_id}\n"
                            f"Message ID: {message_id}\n"
                            f"Sender ID: {saved['sender_id']}\n\n"
                            f"CONTENT:\n{saved['content'] or '[media/no text]'}"
                        )
                    except Exception:
                        pass

    except Exception:
        log.exception("Deleted message handler error")


# =========================
# STARTUP
# =========================

async def start_mtproto():
    if API_ID == 12345678 or API_HASH == "PUT_API_HASH_HERE":
        log.warning(
            "MTProto is not configured. Fill API_ID/API_HASH to enable "
            "the user client."
        )
        return

    try:
        await tg_client.start()
        me = await tg_client.get_me()
        log.info(
            "MTProto connected as @%s (%s)",
            getattr(me, "username", None),
            getattr(me, "id", None)
        )
    except Exception:
        log.exception("MTProto startup failed")


async def main():
    db_init()

    if BOT_TOKEN == "PUT_BOT_TOKEN_HERE":
        raise RuntimeError("Fill BOT_TOKEN in main.py")

    if OWNER_ID == 123456789:
        log.warning("OWNER_ID is still the placeholder.")

    ensure_user(OWNER_ID)
    set_admin(OWNER_ID, True)

    await start_mtproto()

    log.info("Bot starting...")
    await dp.start_polling(bot)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
