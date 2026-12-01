"""Экран точки: меняющийся QR-код в чате рабочего телефона филиала.

Привязка экрана и одноразовые токены хранятся в существующей таблице system_settings:
- screen:<код филиала> → telegram_id экрана;
- screen_tok:<HMAC-SHA256 токена> → <код филиала>:<unix-время истечения>.

Сырой токен и QR_SECRET_KEY нигде не сохраняются в базе и не попадают в логи.
В логах — только uid_tag(...) и код филиала.
"""
import asyncio
import hashlib
import hmac
import html
import io
import logging
import re
import secrets
import time
from dataclasses import dataclass
from typing import Awaitable, Callable

import qrcode
import telebot
from qrcode.image.pure import PyPNGImage
from telebot.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputFile,
    InputMediaPhoto,
    KeyboardButton,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)

import db
import qr

logger = logging.getLogger(__name__)

# Права управления экраном: Управляющий своего филиала и Администратор
SCREEN_ROLES = (db.ROLE_BRANCH_ADMIN, db.ROLE_SUPERADMIN)

SCREEN_START_PREFIX = "scr_"
SCREEN_KEY_PREFIX = "screen:"
TOKEN_KEY_PREFIX = "screen_tok:"

TOKEN_TTL_SECONDS = 10 * 60                   # одноразовая ссылка действует 10 минут
REFRESH_INTERVAL_SECONDS = qr.QR_WINDOW_SECONDS  # обновление картинки каждые 15 секунд
MAX_DISPLAY_SECONDS = 12 * 60 * 60            # автоостановка показа через 12 часов
MAX_CONSECUTIVE_ERRORS = 5

BTN_SHOW_QR = "▶️ Показать QR"
BTN_STOP_QR = "⏹ Стоп"
SCREEN_BUTTONS = {BTN_SHOW_QR, BTN_STOP_QR}
SCREEN_ALLOWED_COMMANDS = {"/start", "/help", "/cancel"}

NO_RIGHTS_TEXT = "⛔️ Экраном точки управляет Управляющий своего филиала или Администратор."
QR_NOT_CONFIGURED_TEXT = "⚠️ Отметка не настроена: впишите QR_SECRET_KEY в .env и перезапустите бота."
QR_NOT_SET_SCREEN_TEXT = "⚠️ Отметка не настроена. Сообщите руководителю."
BAD_TOKEN_TEXT = (
    "⚠️ Ссылка для привязки экрана недействительна или устарела. "
    "Запросите новую у руководителя (/screen)."
)
ALREADY_EMPLOYEE_TEXT = (
    "⚠️ Этот аккаунт уже зарегистрирован как сотрудник. "
    "Откройте ссылку на отдельном рабочем телефоне точки."
)
SCREEN_DISCONNECTED_TEXT = "🔌 Экран отключён."
DISPLAY_STOPPED_TEXT = f"⏹ Показ остановлен, нажмите «{BTN_SHOW_QR}»."
SCREEN_ONLY_TEXT = f"📺 Это экран точки. Используйте кнопки «{BTN_SHOW_QR}» и «{BTN_STOP_QR}»."

_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{16,60}")
_BRANCH_CODE_RE = re.compile(r"[a-z0-9]{1,20}")


@dataclass
class _Runtime:
    bot: telebot.async_telebot.AsyncTeleBot
    branches: list[str]
    branch_codes: dict[str, str]
    get_secret: Callable[[], str]
    get_bot_username: Callable[[], Awaitable[str]]
    get_user_with_role: Callable
    can_manage_branch: Callable
    uid_tag: Callable[[int], str]
    remove_buttons: Callable
    bad_callback_text: str
    no_rights_text: str


_rt: _Runtime | None = None
_active_tasks: dict[int, asyncio.Task] = {}
_starting_screens: set[int] = set()


# Точки подмены времени и ожидания для тестов
def _now() -> float:
    return time.time()


async def _sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


# =====================================================================
# ЧИСТЫЕ ФУНКЦИИ: QR, ХЭШ ТОКЕНА, КЛАВИАТУРЫ, ОШИБКИ TELEGRAM
# =====================================================================
def build_qr_link(bot_username: str, secret: str, branch_code: str, ts: int) -> str:
    """Точно такой же формат содержимого QR, как в qr.py."""
    return qr.make_link(bot_username, qr.make_payload(secret, branch_code, ts))


def render_qr_png(data: str) -> bytes:
    """Сгенерировать PNG-картинку QR в памяти без Pillow (qrcode + pypng)."""
    code = qrcode.QRCode(
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=10,
        border=4,
    )
    code.add_data(data)
    code.make(fit=True)
    img = code.make_image(image_factory=PyPNGImage)
    buf = io.BytesIO()
    img.save(buf)
    return buf.getvalue()


async def make_qr_png(data: str) -> bytes:
    """Генерация QR PNG в отдельном потоке, чтобы не блокировать цикл событий."""
    return await asyncio.to_thread(render_qr_png, data)


def qr_caption(branch_name: str) -> str:
    return (
        f"📷 <b>Филиал «{html.escape(branch_name)}»</b>\n"
        f"🔄 Обновляется каждые {REFRESH_INTERVAL_SECONDS} секунд"
    )


def hash_token(token: str, secret: str) -> str:
    """HMAC-SHA256 одноразового токена: сырой токен в базу не пишется."""
    if secret:
        return hmac.new(secret.encode(), token.encode(), hashlib.sha256).hexdigest()
    return hashlib.sha256(token.encode()).hexdigest()


def get_screen_keyboard() -> ReplyKeyboardMarkup:
    markup = ReplyKeyboardMarkup(resize_keyboard=True)
    markup.add(KeyboardButton(BTN_SHOW_QR), KeyboardButton(BTN_STOP_QR))
    return markup


def get_screen_branches_keyboard(branches: list[str], branch_codes: dict[str, str]) -> InlineKeyboardMarkup:
    markup = InlineKeyboardMarkup()
    for b in branches:
        code = branch_codes.get(b)
        if code:
            markup.add(InlineKeyboardButton(text=f"🏢 {b}", callback_data=f"screen_branch:{code}"))
    markup.add(InlineKeyboardButton(text="❌ Отмена", callback_data="cancel_action"))
    return markup


def get_screen_panel_keyboard(branch_code: str, has_screen: bool) -> InlineKeyboardMarkup | None:
    if not has_screen:
        return None
    markup = InlineKeyboardMarkup()
    markup.add(InlineKeyboardButton(text="🔌 Отключить экран", callback_data=f"screen_off:{branch_code}"))
    markup.add(InlineKeyboardButton(text="❌ Закрыть", callback_data="cancel_action"))
    return markup


def is_allowed_for_screen(update) -> bool:
    """Что разрешено аккаунту экрана в AccessMiddleware."""
    if isinstance(update, telebot.types.CallbackQuery):
        return False
    text = (update.text or "").strip()
    if text in SCREEN_BUTTONS:
        return True
    command = text.split()[0].split("@")[0].lower() if text else ""
    return command in SCREEN_ALLOWED_COMMANDS


def _classify_edit_error(exc: Exception) -> tuple[str, int | None]:
    """Разбор ошибки Telegram при правке медиа: (действие, пауза_в_сек)."""
    error_code = getattr(exc, "error_code", None)
    desc = (getattr(exc, "description", None) or str(exc) or "").lower()
    result_json = getattr(exc, "result_json", None) or {}

    if "message is not modified" in desc:
        return "ignore", None
    if error_code == 429 or "too many requests" in desc or "retry after" in desc:
        retry_after = None
        if isinstance(result_json, dict):
            retry_after = (result_json.get("parameters") or {}).get("retry_after")
        if retry_after is None:
            m = re.search(r"retry after (\d+)", desc)
            if m:
                retry_after = int(m.group(1))
        return "rate_limit", retry_after
    if any(s in desc for s in (
        "message to edit not found",
        "message_id_invalid",
        "message can't be edited",
        "message not found",
    )):
        return "deleted", None
    if error_code == 403 or any(s in desc for s in (
        "bot was blocked",
        "user is deactivated",
        "chat not found",
    )):
        return "forbidden", None
    return "transient", None


# =====================================================================
# ХРАНЕНИЕ В system_settings (БЕЗ НОВЫХ ТАБЛИЦ И МИГРАЦИЙ)
# =====================================================================
def _branch_name_by_code(branch_code: str) -> str | None:
    if not _rt:
        return None
    for name, code in _rt.branch_codes.items():
        if code == branch_code:
            return name
    return None


async def cleanup_expired_tokens() -> None:
    now = int(_now())
    for key, val in await db.get_settings_by_prefix(TOKEN_KEY_PREFIX):
        try:
            _, exp_str = val.rsplit(":", 1)
            if now > int(exp_str):
                await db.delete_setting(key)
        except ValueError:
            await db.delete_setting(key)


async def revoke_branch_tokens(branch_code: str) -> None:
    now = int(_now())
    for key, val in await db.get_settings_by_prefix(TOKEN_KEY_PREFIX):
        try:
            code, exp_str = val.rsplit(":", 1)
            if code == branch_code or now > int(exp_str):
                await db.delete_setting(key)
        except ValueError:
            await db.delete_setting(key)


async def create_bind_token(branch_code: str, secret: str) -> str:
    """Создать одноразовый токен привязки (в базу пишется только HMAC и срок)."""
    await cleanup_expired_tokens()
    token = secrets.token_urlsafe(24)
    expires_at = int(_now()) + TOKEN_TTL_SECONDS
    key = f"{TOKEN_KEY_PREFIX}{hash_token(token, secret)}"
    await db.set_setting(key, f"{branch_code}:{expires_at}")
    return token


async def consume_bind_token(token: str, secret: str) -> str | None:
    """Атомарно погасить одноразовый токен. Возвращает код филиала или None."""
    if not _TOKEN_RE.fullmatch(token or ""):
        return None
    key = f"{TOKEN_KEY_PREFIX}{hash_token(token, secret)}"
    raw = await db.pop_setting(key)
    if not raw or ":" not in raw:
        return None
    try:
        branch_code, exp_str = raw.rsplit(":", 1)
        expires_at = int(exp_str)
    except ValueError:
        return None
    if int(_now()) > expires_at:
        return None
    return branch_code


async def get_branch_screen(branch_code: str) -> int | None:
    raw = await db.get_setting(f"{SCREEN_KEY_PREFIX}{branch_code}")
    return int(raw) if raw and raw.isascii() and raw.isdigit() else None


async def get_screen_branch(telegram_id: int) -> str | None:
    target = str(telegram_id)
    for key, val in await db.get_settings_by_prefix(SCREEN_KEY_PREFIX):
        if val == target:
            return key[len(SCREEN_KEY_PREFIX):]
    return None


async def bind_screen(branch_code: str, telegram_id: int) -> tuple[int | None, str | None]:
    """Привязать экран к филиалу. Возвращает (прежний_screen_id_этого_филиала, прежний_филиал_этого_телефона)."""
    prev_branch = await get_screen_branch(telegram_id)
    if prev_branch and prev_branch != branch_code:
        await db.delete_setting(f"{SCREEN_KEY_PREFIX}{prev_branch}")
    else:
        prev_branch = None
    old_val = await db.swap_setting(f"{SCREEN_KEY_PREFIX}{branch_code}", str(telegram_id))
    old_screen_id = int(old_val) if old_val and old_val.isascii() and old_val.isdigit() else None
    return old_screen_id, prev_branch


async def unbind_branch_screen(branch_code: str) -> int | None:
    old_val = await db.pop_setting(f"{SCREEN_KEY_PREFIX}{branch_code}")
    return int(old_val) if old_val and old_val.isascii() and old_val.isdigit() else None


# =====================================================================
# УПРАВЛЕНИЕ ЗАДАЧАМИ ПОКАЗА QR
# =====================================================================
def is_displaying(screen_id: int) -> bool:
    task = _active_tasks.get(screen_id)
    return screen_id in _starting_screens or (task is not None and not task.done())


def stop_screen_task(screen_id: int) -> bool:
    was_starting = screen_id in _starting_screens
    _starting_screens.discard(screen_id)
    task = _active_tasks.pop(screen_id, None)
    if task and not task.done():
        task.cancel()
        return True
    return was_starting


def stop_all_tasks() -> None:
    for task in list(_active_tasks.values()):
        if not task.done():
            task.cancel()
    _active_tasks.clear()
    _starting_screens.clear()


async def _safe_send(bot, chat_id: int, text: str, uid_tag, branch_code: str, **kwargs) -> None:
    try:
        await bot.send_message(chat_id, text, **kwargs)
    except Exception as e:
        logger.warning(
            "screen: не удалось отправить сообщение (%s, филиал %s, %s)",
            uid_tag(chat_id), branch_code, type(e).__name__,
        )


async def _refresh_loop(
    screen_id: int,
    message_id: int,
    branch_code: str,
    branch_name: str,
    started_at: float,
) -> None:
    rt = _rt
    consecutive_errors = 0
    try:
        while True:
            await _sleep(REFRESH_INTERVAL_SECONDS)
            now = _now()
            if now - started_at >= MAX_DISPLAY_SECONDS:
                logger.info("screen: лимит времени показа (%s, филиал %s)", rt.uid_tag(screen_id), branch_code)
                await _safe_send(
                    rt.bot, screen_id, DISPLAY_STOPPED_TEXT, rt.uid_tag, branch_code,
                    reply_markup=get_screen_keyboard(),
                )
                return

            if await get_screen_branch(screen_id) != branch_code:
                return

            secret = rt.get_secret()
            if not secret:
                await _safe_send(
                    rt.bot, screen_id, QR_NOT_SET_SCREEN_TEXT, rt.uid_tag, branch_code,
                    reply_markup=get_screen_keyboard(),
                )
                return

            username = await rt.get_bot_username()
            link = build_qr_link(username, secret, branch_code, int(now))
            png_bytes = await make_qr_png(link)
            media = InputMediaPhoto(
                InputFile(io.BytesIO(png_bytes), file_name="qr.png"),
                caption=qr_caption(branch_name),
                parse_mode="HTML",
            )
            try:
                await rt.bot.edit_message_media(media, chat_id=screen_id, message_id=message_id)
                consecutive_errors = 0
            except asyncio.CancelledError:
                raise
            except Exception as e:
                action, retry_after = _classify_edit_error(e)
                if action == "ignore":
                    logger.warning(
                        "screen: сообщение не изменилось (%s, филиал %s)",
                        rt.uid_tag(screen_id), branch_code,
                    )
                    consecutive_errors = 0
                    continue
                if action == "rate_limit":
                    wait_sec = max(1, int(retry_after or REFRESH_INTERVAL_SECONDS))
                    logger.warning(
                        "screen: лимит Telegram (%s, филиал %s), пауза %s с",
                        rt.uid_tag(screen_id), branch_code, wait_sec,
                    )
                    await _sleep(wait_sec)
                    continue
                if action == "deleted":
                    logger.warning(
                        "screen: сообщение с QR удалено (%s, филиал %s)",
                        rt.uid_tag(screen_id), branch_code,
                    )
                    await _safe_send(
                        rt.bot, screen_id,
                        f"⚠️ Сообщение с QR было удалено, показ остановлен. Нажмите «{BTN_SHOW_QR}».",
                        rt.uid_tag, branch_code,
                        reply_markup=get_screen_keyboard(),
                    )
                    return
                if action == "forbidden":
                    logger.warning(
                        "screen: чат экрана недоступен (%s, филиал %s)",
                        rt.uid_tag(screen_id), branch_code,
                    )
                    return
                consecutive_errors += 1
                logger.warning(
                    "screen: ошибка обновления QR (%s, филиал %s, %s)",
                    rt.uid_tag(screen_id), branch_code, type(e).__name__,
                )
                if consecutive_errors >= MAX_CONSECUTIVE_ERRORS:
                    await _safe_send(
                        rt.bot, screen_id,
                        f"⚠️ Не удалось обновить QR, показ остановлен. Нажмите «{BTN_SHOW_QR}».",
                        rt.uid_tag, branch_code,
                        reply_markup=get_screen_keyboard(),
                    )
                    return
    except asyncio.CancelledError:
        raise
    finally:
        if _active_tasks.get(screen_id) is asyncio.current_task():
            _active_tasks.pop(screen_id, None)


async def start_display(screen_id: int, branch_code: str, branch_name: str) -> bool:
    """Отправить первый QR и запустить задачу обновления (не плодит вторую задачу)."""
    rt = _rt
    if is_displaying(screen_id):
        await rt.bot.send_message(screen_id, "ℹ️ QR уже показывается.", reply_markup=get_screen_keyboard())
        return False

    secret = rt.get_secret()
    if not secret:
        await rt.bot.send_message(screen_id, QR_NOT_SET_SCREEN_TEXT, reply_markup=get_screen_keyboard())
        return False

    _starting_screens.add(screen_id)
    try:
        username = await rt.get_bot_username()
        started_at = _now()
        link = build_qr_link(username, secret, branch_code, int(started_at))
        png_bytes = await make_qr_png(link)
        sent = await rt.bot.send_photo(
            screen_id,
            InputFile(io.BytesIO(png_bytes), file_name="qr.png"),
            caption=qr_caption(branch_name),
            parse_mode="HTML",
            protect_content=True,
            reply_markup=get_screen_keyboard(),
        )
        if screen_id not in _starting_screens:
            return False
    except Exception as e:
        logger.warning(
            "screen: не удалось отправить QR (%s, филиал %s, %s)",
            rt.uid_tag(screen_id), branch_code, type(e).__name__,
        )
        await _safe_send(
            rt.bot, screen_id,
            f"⚠️ Не удалось показать QR. Попробуйте нажать «{BTN_SHOW_QR}» ещё раз.",
            rt.uid_tag, branch_code,
            reply_markup=get_screen_keyboard(),
        )
        return False
    finally:
        _starting_screens.discard(screen_id)

    task = asyncio.create_task(_refresh_loop(screen_id, sent.message_id, branch_code, branch_name, started_at))
    _active_tasks[screen_id] = task
    logger.info("screen: показ запущен (%s, филиал %s)", rt.uid_tag(screen_id), branch_code)
    return True


# =====================================================================
# ОБРАБОТЧИКИ КОМАНД И КНОПОК
# =====================================================================
async def _show_screen_panel(chat_id: int, actor_id: int, branch: str) -> None:
    rt = _rt
    branch_code = rt.branch_codes.get(branch)
    if not branch_code:
        await rt.bot.send_message(chat_id, f"⚠️ Для филиала «{branch}» не задан код QR.")
        return

    secret = rt.get_secret()
    if not secret:
        await rt.bot.send_message(chat_id, QR_NOT_CONFIGURED_TEXT)
        return

    username = await rt.get_bot_username()
    token = await create_bind_token(branch_code, secret)
    link = qr.make_link(username, f"{SCREEN_START_PREFIX}{token}")
    current_screen = await get_branch_screen(branch_code)

    logger.info("screen: %s создал ссылку привязки для филиала %s", rt.uid_tag(actor_id), branch_code)

    status_line = (
        "✅ подключён (новая привязка заменит текущий экран)."
        if current_screen is not None
        else "не подключён."
    )
    text = (
        f"📺 <b>Экран филиала «{html.escape(branch)}»</b>\n"
        f"Статус: {status_line}\n\n"
        f"Одноразовая ссылка для привязки (действует {TOKEN_TTL_SECONDS // 60} минут):\n"
        f"{html.escape(link)}\n\n"
        "<i>Откройте эту ссылку в Telegram на рабочем телефоне точки — он станет экраном этого филиала.</i>"
    )
    await rt.bot.send_message(
        chat_id,
        text,
        parse_mode="HTML",
        reply_markup=get_screen_panel_keyboard(branch_code, current_screen is not None),
    )


async def cmd_screen(message: telebot.types.Message) -> None:
    rt = _rt
    user = await rt.get_user_with_role(message.from_user.id, SCREEN_ROLES)
    if not user:
        await rt.bot.send_message(message.chat.id, NO_RIGHTS_TEXT)
        return
    if not rt.get_secret():
        await rt.bot.send_message(message.chat.id, QR_NOT_CONFIGURED_TEXT)
        return
    if user['role'] == db.ROLE_SUPERADMIN:
        await rt.bot.send_message(
            message.chat.id,
            "📺 Выберите филиал для настройки экрана точки:",
            reply_markup=get_screen_branches_keyboard(rt.branches, rt.branch_codes),
        )
        return
    await _show_screen_panel(message.chat.id, message.from_user.id, user['branch'])


async def process_screen_branch(call: telebot.types.CallbackQuery) -> None:
    rt = _rt
    m = re.fullmatch(r"screen_branch:([a-z0-9]{1,20})", call.data or "", re.ASCII)
    branch_code = m.group(1) if m else None
    branch = _branch_name_by_code(branch_code) if branch_code else None
    if not branch:
        await rt.bot.answer_callback_query(call.id, rt.bad_callback_text)
        return
    user = await rt.get_user_with_role(call.from_user.id, SCREEN_ROLES)
    if not user or not rt.can_manage_branch(user, branch):
        await rt.bot.answer_callback_query(call.id, rt.no_rights_text, show_alert=True)
        return
    await rt.bot.answer_callback_query(call.id)
    await rt.remove_buttons(call)
    await _show_screen_panel(call.message.chat.id, call.from_user.id, branch)


async def process_screen_disconnect(call: telebot.types.CallbackQuery) -> None:
    rt = _rt
    m = re.fullmatch(r"screen_off:([a-z0-9]{1,20})", call.data or "", re.ASCII)
    branch_code = m.group(1) if m else None
    branch = _branch_name_by_code(branch_code) if branch_code else None
    if not branch:
        await rt.bot.answer_callback_query(call.id, rt.bad_callback_text)
        return
    user = await rt.get_user_with_role(call.from_user.id, SCREEN_ROLES)
    if not user or not rt.can_manage_branch(user, branch):
        await rt.bot.answer_callback_query(call.id, rt.no_rights_text, show_alert=True)
        return

    old_screen_id = await unbind_branch_screen(branch_code)
    await revoke_branch_tokens(branch_code)
    await rt.remove_buttons(call)

    if old_screen_id is None:
        await rt.bot.answer_callback_query(call.id, "Экран уже отключён.")
        return

    stop_screen_task(old_screen_id)
    logger.info(
        "screen: %s отключил экран %s филиала %s",
        rt.uid_tag(call.from_user.id), rt.uid_tag(old_screen_id), branch_code,
    )
    await rt.bot.answer_callback_query(call.id, "Экран отключён")
    await rt.bot.send_message(
        call.message.chat.id,
        f"🔌 Экран филиала «{html.escape(branch)}» отключён.",
        parse_mode="HTML",
    )
    await _safe_send(
        rt.bot, old_screen_id, SCREEN_DISCONNECTED_TEXT, rt.uid_tag, branch_code,
        reply_markup=ReplyKeyboardRemove(),
    )


async def handle_bind_start(message: telebot.types.Message, payload: str) -> None:
    """Обработка /start scr_<токен> на рабочем телефоне точки."""
    rt = _rt
    uid = message.from_user.id
    secret = rt.get_secret()
    if not secret:
        await rt.bot.send_message(message.chat.id, QR_NOT_SET_SCREEN_TEXT)
        return

    # Зарегистрированный сотрудник не превращается в экран и не сжигает токен случайно
    if await db.get_user(uid) is not None:
        await rt.bot.send_message(message.chat.id, ALREADY_EMPLOYEE_TEXT)
        return

    token = payload[len(SCREEN_START_PREFIX):]
    branch_code = await consume_bind_token(token, secret)
    branch = _branch_name_by_code(branch_code) if branch_code else None
    if not branch_code or not branch:
        current_branch = await get_screen_branch(uid)
        markup = get_screen_keyboard() if current_branch else ReplyKeyboardRemove()
        logger.info("screen: отклонён токен привязки от %s", rt.uid_tag(uid))
        await rt.bot.send_message(message.chat.id, BAD_TOKEN_TEXT, reply_markup=markup)
        return

    await rt.bot.delete_state(uid, message.chat.id)
    old_screen_id, prev_branch = await bind_screen(branch_code, uid)
    if prev_branch:
        stop_screen_task(uid)
    if old_screen_id is not None and old_screen_id != uid:
        stop_screen_task(old_screen_id)
        logger.info(
            "screen: экран %s филиала %s заменён на %s",
            rt.uid_tag(old_screen_id), branch_code, rt.uid_tag(uid),
        )
        await _safe_send(
            rt.bot,
            old_screen_id,
            f"{SCREEN_DISCONNECTED_TEXT} К филиалу подключили другой телефон.",
            rt.uid_tag,
            branch_code,
            reply_markup=ReplyKeyboardRemove(),
        )
    else:
        logger.info("screen: экран %s привязан к филиалу %s", rt.uid_tag(uid), branch_code)

    await rt.bot.send_message(
        message.chat.id,
        f"📺 <b>Экран филиала «{html.escape(branch)}» подключён.</b>\n\n"
        f"Нажмите «{BTN_SHOW_QR}», чтобы вывести QR-код отметки прихода.",
        parse_mode="HTML",
        reply_markup=get_screen_keyboard(),
    )


async def handle_screen_start(message: telebot.types.Message) -> bool:
    """Обычный /start на уже привязанном экране: без регистрации и без меню сотрудника."""
    rt = _rt
    branch_code = await get_screen_branch(message.from_user.id)
    if not branch_code:
        return False
    branch = _branch_name_by_code(branch_code) or branch_code
    await rt.bot.send_message(
        message.chat.id,
        f"📺 <b>Экран филиала «{html.escape(branch)}»</b>\n\n"
        f"Нажмите «{BTN_SHOW_QR}», чтобы вывести QR-код, или «{BTN_STOP_QR}», чтобы остановить показ.",
        parse_mode="HTML",
        reply_markup=get_screen_keyboard(),
    )
    return True


async def handle_screen_help(message: telebot.types.Message) -> bool:
    rt = _rt
    branch_code = await get_screen_branch(message.from_user.id)
    if not branch_code:
        return False
    branch = _branch_name_by_code(branch_code) or branch_code
    await rt.bot.send_message(
        message.chat.id,
        f"📺 <b>Экран филиала «{html.escape(branch)}»</b>\n\n"
        f"• <b>{BTN_SHOW_QR}</b> — показать QR для отметки прихода (обновляется каждые {REFRESH_INTERVAL_SECONDS} с)\n"
        f"• <b>{BTN_STOP_QR}</b> — остановить показ",
        parse_mode="HTML",
        reply_markup=get_screen_keyboard(),
    )
    return True


async def handle_screen_cancel(message: telebot.types.Message, current_state) -> bool:
    rt = _rt
    branch_code = await get_screen_branch(message.from_user.id)
    if not branch_code:
        return False
    if current_state is not None:
        await rt.bot.delete_state(message.from_user.id, message.chat.id)
    await rt.bot.send_message(
        message.chat.id,
        f"ℹ️ Нет активных действий для отмены. Используйте «{BTN_SHOW_QR}» и «{BTN_STOP_QR}».",
        reply_markup=get_screen_keyboard(),
    )
    return True


async def handle_show_qr(message: telebot.types.Message) -> None:
    rt = _rt
    uid = message.from_user.id
    branch_code = await get_screen_branch(uid)
    if not branch_code:
        await rt.bot.send_message(message.chat.id, SCREEN_DISCONNECTED_TEXT, reply_markup=ReplyKeyboardRemove())
        return
    branch = _branch_name_by_code(branch_code)
    if not branch:
        await rt.bot.send_message(message.chat.id, SCREEN_DISCONNECTED_TEXT, reply_markup=ReplyKeyboardRemove())
        return
    await start_display(uid, branch_code, branch)


async def handle_stop_qr(message: telebot.types.Message) -> None:
    rt = _rt
    uid = message.from_user.id
    branch_code = await get_screen_branch(uid)
    stopped = stop_screen_task(uid)
    if not branch_code:
        await rt.bot.send_message(message.chat.id, SCREEN_DISCONNECTED_TEXT, reply_markup=ReplyKeyboardRemove())
        return
    if stopped:
        logger.info("screen: показ остановлен (%s, филиал %s)", rt.uid_tag(uid), branch_code)
        await rt.bot.send_message(message.chat.id, DISPLAY_STOPPED_TEXT, reply_markup=get_screen_keyboard())
    else:
        await rt.bot.send_message(
            message.chat.id,
            f"ℹ️ Показ уже остановлен. Нажмите «{BTN_SHOW_QR}», чтобы начать.",
            reply_markup=get_screen_keyboard(),
        )


def register(
    bot,
    *,
    branches: list[str],
    branch_codes: dict[str, str],
    get_secret: Callable[[], str],
    get_bot_username: Callable[[], Awaitable[str]],
    get_user_with_role: Callable,
    can_manage_branch: Callable,
    uid_tag: Callable[[int], str],
    remove_buttons: Callable,
    bad_callback_text: str,
    no_rights_text: str,
) -> None:
    """Подключить обработчики экрана точки к боту (вызывается из bot.py до unknown_text)."""
    global _rt
    _rt = _Runtime(
        bot=bot,
        branches=branches,
        branch_codes=branch_codes,
        get_secret=get_secret,
        get_bot_username=get_bot_username,
        get_user_with_role=get_user_with_role,
        can_manage_branch=can_manage_branch,
        uid_tag=uid_tag,
        remove_buttons=remove_buttons,
        bad_callback_text=bad_callback_text,
        no_rights_text=no_rights_text,
    )
    bot.register_message_handler(cmd_screen, commands=['screen'])
    bot.register_callback_query_handler(process_screen_branch, func=lambda c: (c.data or "").startswith("screen_branch:"))
    bot.register_callback_query_handler(process_screen_disconnect, func=lambda c: (c.data or "").startswith("screen_off:"))
    bot.register_message_handler(handle_show_qr, func=lambda m: m.text == BTN_SHOW_QR)
    bot.register_message_handler(handle_stop_qr, func=lambda m: m.text == BTN_STOP_QR)
