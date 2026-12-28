"""Точка входа операционного бота (каркас для второго проекта в этом репозитории).

Запуск:
    python -m oper_bot.bot

Требует отдельный токен OPER_BOT_TOKEN в .env (не должен совпадать с BOT_TOKEN).
"""
import asyncio
import logging
import os

from dotenv import load_dotenv
from telebot.async_telebot import AsyncTeleBot

import db
from core.permissions import Permission, has_permission, is_active_user

load_dotenv()

logger = logging.getLogger(__name__)

NO_ACCESS_TEXT = "🚫 Доступ к опер-боту открыт только операционному руководству."
HELP_TEXT = (
    "📊 <b>Опер-бот (каркас готов)</b>\n\n"
    "Этот бот работает поверх общей базы и ядра <code>core/</code>.\n"
    "Доступные команды сейчас:\n"
    "• /start — проверка доступа\n"
    "• /help — справка\n"
    "• /cancel — отмена текущего действия"
)


def get_oper_token() -> str:
    """Токен второго бота из .env. Не может совпадать с основным BOT_TOKEN."""
    oper_token = os.getenv("OPER_BOT_TOKEN", "").strip()
    main_token = os.getenv("BOT_TOKEN", "").strip()
    if not oper_token:
        raise RuntimeError("Не задан OPER_BOT_TOKEN в .env — укажите отдельный токен из @BotFather.")
    if main_token and oper_token == main_token:
        raise RuntimeError("OPER_BOT_TOKEN не должен совпадать с BOT_TOKEN (один токен — один бот).")
    return oper_token


def has_oper_access(user) -> bool:
    """Права проверяются по ядру (активный пользователь с правом сетевой аналитики)."""
    return bool(is_active_user(user) and has_permission(user, Permission.VIEW_NETWORK_ANALYTICS))


def create_oper_bot(token: str) -> AsyncTeleBot:
    oper_bot = AsyncTeleBot(token)

    @oper_bot.message_handler(commands=["start", "help"])
    async def cmd_start(message):
        user = await db.get_user(message.from_user.id)
        if not has_oper_access(user):
            await oper_bot.send_message(message.chat.id, NO_ACCESS_TEXT)
            return
        await oper_bot.send_message(message.chat.id, HELP_TEXT, parse_mode="HTML")

    @oper_bot.message_handler(commands=["cancel"])
    async def cmd_cancel(message):
        await oper_bot.send_message(message.chat.id, "Действие отменено.")

    @oper_bot.message_handler(func=lambda m: True)
    async def fallback_text(message):
        user = await db.get_user(message.from_user.id)
        if not has_oper_access(user):
            await oper_bot.send_message(message.chat.id, NO_ACCESS_TEXT)
            return
        await oper_bot.send_message(message.chat.id, "Команда пока не добавлена. Нажмите /help.")

    return oper_bot


async def main():
    token = get_oper_token()
    first_admin_raw = os.getenv("FIRST_SUPERADMIN_ID", "").strip()
    first_admin_id = int(first_admin_raw) if first_admin_raw.isdigit() else 0
    await db.init_db(first_admin_id)
    oper_bot = create_oper_bot(token)
    logger.info("Опер-бот запущен.")
    await oper_bot.infinity_polling(skip_pending=True)


if __name__ == "__main__":
    asyncio.run(main())
