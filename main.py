import asyncio
import logging
import os
from datetime import datetime, timezone
from pathlib import Path

import aiosqlite

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatType, ParseMode
from aiogram.exceptions import TelegramRetryAfter
from aiogram.filters import CommandStart, Command
from aiogram.types import (
    Message,
    KeyboardButton,
    ReplyKeyboardMarkup,
)


# ==================================================
# НАСТРОЙКИ
# ==================================================

BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN не задан в переменных окружения")

TARGET_GROUP_ID = os.getenv("TARGET_GROUP_ID")
if not TARGET_GROUP_ID:
    raise RuntimeError("TARGET_GROUP_ID не задан в переменных окружения")
TARGET_GROUP_ID = int(TARGET_GROUP_ID)

TARGET_TOPIC_ID = os.getenv("TARGET_TOPIC_ID")
if not TARGET_TOPIC_ID:
    raise RuntimeError("TARGET_TOPIC_ID не задан в переменных окружения")
TARGET_TOPIC_ID = int(TARGET_TOPIC_ID)

DATA_DIR = Path(os.environ.get("DATA_DIR", "/app/data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_NAME = str(DATA_DIR / "content_bot.sqlite3")

CATEGORIES = {
    "posts": "posts",
    "fyps": "fyps",
    "content": "content",
}
CATEGORY_BY_LABEL = {label: key for key, label in CATEGORIES.items()}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
logger = logging.getLogger(__name__)


# ==================================================
# КЛАВИАТУРЫ
# ==================================================

def main_menu():
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(text="posts"),
                KeyboardButton(text="fyps"),
            ],
            [
                KeyboardButton(text="content"),
            ],
        ],
        resize_keyboard=True,
    )


def upload_menu():
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="Готово")],
            [KeyboardButton(text="Отмена")],
        ],
        resize_keyboard=True,
    )


# ==================================================
# БАЗА ДАННЫХ
# ==================================================

async def init_db():
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS sessions (
                user_id INTEGER PRIMARY KEY,
                category TEXT NOT NULL,
                stage TEXT NOT NULL,
                chat_id INTEGER NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS uploads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                chat_id INTEGER NOT NULL,
                UNIQUE(user_id, chat_id, message_id)
            )
            """
        )
        await db.commit()


async def get_session(user_id):
    async with aiosqlite.connect(DB_NAME) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT * FROM sessions WHERE user_id = ?",
            (user_id,),
        )
        return await cursor.fetchone()


async def create_session(user_id, category, chat_id):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(
            "DELETE FROM uploads WHERE user_id = ?",
            (user_id,),
        )
        await db.execute(
            """
            INSERT INTO sessions (
                user_id,
                category,
                stage,
                chat_id,
                created_at
            )
            VALUES (?, ?, 'uploading', ?, ?)
            ON CONFLICT(user_id)
            DO UPDATE SET
                category = excluded.category,
                stage = 'uploading',
                chat_id = excluded.chat_id,
                created_at = excluded.created_at
            """,
            (
                user_id,
                category,
                chat_id,
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        await db.commit()


async def set_stage(user_id, stage):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(
            "UPDATE sessions SET stage = ? WHERE user_id = ?",
            (stage, user_id),
        )
        await db.commit()


async def add_upload(user_id, chat_id, message_id):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(
            """
            INSERT OR IGNORE INTO uploads (
                user_id,
                message_id,
                chat_id
            )
            VALUES (?, ?, ?)
            """,
            (user_id, message_id, chat_id),
        )
        await db.commit()


async def get_uploads(user_id):
    async with aiosqlite.connect(DB_NAME) as db:
        cursor = await db.execute(
            """
            SELECT message_id, chat_id
            FROM uploads
            WHERE user_id = ?
            ORDER BY id
            """,
            (user_id,),
        )
        return await cursor.fetchall()


async def count_uploads(user_id):
    async with aiosqlite.connect(DB_NAME) as db:
        cursor = await db.execute(
            "SELECT COUNT(*) FROM uploads WHERE user_id = ?",
            (user_id,),
        )
        result = await cursor.fetchone()
        return result[0]


async def delete_session(user_id):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(
            "DELETE FROM uploads WHERE user_id = ?",
            (user_id,),
        )
        await db.execute(
            "DELETE FROM sessions WHERE user_id = ?",
            (user_id,),
        )
        await db.commit()


# ==================================================
# ПРОВЕРКА УЧАСТНИКА ГРУППЫ
# ==================================================

async def is_allowed(bot, user_id):
    try:
        member = await bot.get_chat_member(TARGET_GROUP_ID, user_id)
        status = getattr(member.status, "value", member.status)

        if status in ("creator", "administrator", "member"):
            return True

        if status == "restricted" and getattr(member, "is_member", False):
            return True

        return False
    except Exception as error:
        logger.warning(
            "Membership check error for %s: %s",
            user_id,
            error,
        )
        return False


async def access_denied(message: Message):
    await message.answer(
        "⛔ Доступ закрыт.\n\n"
        "Пользоваться ботом могут только участники "
        "закрытой группы."
    )


# ==================================================
# ПОДДЕРЖКА ФАЙЛОВ
# ==================================================

def is_file_message(message: Message) -> bool:
    return any(
        [
            message.document,
            message.photo,
            message.video,
            message.animation,
            message.audio,
            message.voice,
            message.video_note,
            message.sticker,
        ]
    )


# ==================================================
# ОТПРАВКА В ГРУППУ
# ==================================================

async def send_content(bot, message: Message, category, uploads):
    username = (
        f"@{message.from_user.username}"
        if message.from_user.username
        else message.from_user.full_name
    )

    header = (
        f"📦 <b>{CATEGORIES[category]}</b>\n"
        f"👤 {username}"
    )

    await bot.send_message(
        chat_id=TARGET_GROUP_ID,
        message_thread_id=TARGET_TOPIC_ID,
        text=header,
    )

    message_ids = [int(row[0]) for row in uploads]
    source_chat_id = int(uploads[0][1])
    copied = 0

    for start in range(0, len(message_ids), 100):
        chunk = message_ids[start : start + 100]
        await bot.copy_messages(
            chat_id=TARGET_GROUP_ID,
            from_chat_id=source_chat_id,
            message_ids=chunk,
            message_thread_id=TARGET_TOPIC_ID,
        )
        copied += len(chunk)

    return copied


# ==================================================
# ЗАПУСК БОТА
# ==================================================

async def main():
    if not BOT_TOKEN:
        raise RuntimeError("Укажи BOT_TOKEN в настройках.")

    await init_db()

    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher()

    @dp.message(CommandStart())
    async def start_handler(message: Message):
        if message.chat.type != ChatType.PRIVATE:
            return

        if not await is_allowed(bot, message.from_user.id):
            await access_denied(message)
            return

        await message.answer(
            "Привет!\n\nВыбери категорию контента:",
            reply_markup=main_menu(),
        )

    @dp.message(Command("cancel"))
    async def cancel_command(message: Message):
        if message.chat.type != ChatType.PRIVATE:
            return

        if not await is_allowed(bot, message.from_user.id):
            await access_denied(message)
            return

        await delete_session(message.from_user.id)
        await message.answer(
            "Загрузка отменена.",
            reply_markup=main_menu(),
        )

    @dp.message(F.text.in_(CATEGORY_BY_LABEL.keys()))
    async def category_text_handler(message: Message):
        if message.chat.type != ChatType.PRIVATE:
            return

        if not await is_allowed(bot, message.from_user.id):
            await access_denied(message)
            return

        category = CATEGORY_BY_LABEL[message.text]
        await create_session(
            message.from_user.id,
            category,
            message.chat.id,
        )

        await message.answer(
            f"Категория: <b>{CATEGORIES[category]}</b>\n\n"
            "Отправляй сюда файлы.\n"
            "Можно отправлять несколько подряд.\n\n"
            "Когда закончишь, нажми «Готово».",
            reply_markup=upload_menu(),
        )

    @dp.message()
    async def message_handler(message: Message):
        if message.chat.type != ChatType.PRIVATE:
            return

        if not message.from_user:
            return

        if not await is_allowed(bot, message.from_user.id):
            await access_denied(message)
            return

        text = (message.text or "").strip()
        session = await get_session(message.from_user.id)

        if not session:
            if text and not text.startswith("/"):
                await message.answer(
                    "Сначала выбери категорию:",
                    reply_markup=main_menu(),
                )
            return

        # Отмена
        if text == "Отмена":
            await delete_session(message.from_user.id)
            await message.answer(
                "Загрузка отменена.\n\nВыбери категорию:",
                reply_markup=main_menu(),
            )
            return

        # Уже идёт отправка — игнорируем повторные нажатия
        if session["stage"] == "sending":
            await message.answer("⏳ Уже отправляю, подожди...")
            return

        if session["stage"] == "uploading":
            # Нажали «Готово»
            if text == "Готово":
                count = await count_uploads(message.from_user.id)
                if count == 0:
                    await message.answer(
                        "Сначала отправь файлы.",
                        reply_markup=upload_menu(),
                    )
                    return

                # Сразу блокируем повторные нажатия
                await set_stage(message.from_user.id, "sending")

                uploads = await get_uploads(message.from_user.id)
                if not uploads:
                    await delete_session(message.from_user.id)
                    await message.answer(
                        "Файлы не найдены.\nНачни загрузку заново:",
                        reply_markup=main_menu(),
                    )
                    return

                category = session["category"]

                try:
                    copied = await send_content(
                        bot,
                        message,
                        category,
                        uploads,
                    )
                except TelegramRetryAfter as error:
                    # Возвращаем возможность нажать «Готово» снова
                    await set_stage(message.from_user.id, "uploading")
                    await message.answer(
                        f"Telegram ограничил отправку.\n"
                        f"Подожди {error.retry_after} секунд "
                        "и повтори попытку.",
                        reply_markup=upload_menu(),
                    )
                    return
                except Exception:
                    logger.exception("Content sending error")
                    await set_stage(message.from_user.id, "uploading")
                    await message.answer(
                        "Не удалось отправить материалы.\n\n"
                        "Проверь права бота в группе и попробуй ещё раз.",
                        reply_markup=upload_menu(),
                    )
                    return

                await delete_session(message.from_user.id)
                await message.answer(
                    "✅ <b>Готово!</b>\n\n"
                    f"Отправлено файлов: <b>{copied}</b>\n"
                    f"Категория: <b>{CATEGORIES[category]}</b>",
                    reply_markup=main_menu(),
                )
                return

            # Обычный текст (не файл) во время загрузки
            if not is_file_message(message):
                await message.answer(
                    "Отправь фото, видео или файл.\n"
                    "Когда закончишь, нажми «Готово».",
                    reply_markup=upload_menu(),
                )
                return

            # Это файл — сохраняем
            await add_upload(
                message.from_user.id,
                message.chat.id,
                message.message_id,
            )
            return

    logger.info("Bot started successfully")

    try:
        await dp.start_polling(
            bot,
            allowed_updates=dp.resolve_used_update_types(),
        )
    finally:
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception:
        logger.exception("FATAL BOT ERROR")
        raise
