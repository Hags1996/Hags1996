"""Вход в мобильное приложение через бота — без новых таблиц.

1. Приложение просит у сервера код и получает ссылку t.me/<бот>?start=login_<код> (5 минут).
2. Человек открывает ссылку в Telegram. Бот точно знает его Telegram ID (его не подделать)
   и спрашивает «Это вы входите в приложение?».
3. Приложение опрашивает сервер этим же кодом со своего телефона и после «✅ Да» получает токены.

В system_settings хранится только SHA-256 кода (сырой код в базу и логи не попадает), хэш устройства,
срок и — после подтверждения — ID пользователя. Код одноразовый: успешный опрос его удаляет.
Опросить код может только тот телефон, который его запросил (сверка хэша устройства).
"""
import hashlib
import hmac
import json
import re
import secrets
import time

import db

START_PREFIX = "login_"
KEY_PREFIX = "applogin:"
TTL_SECONDS = 5 * 60
MAX_PENDING = 500  # защита system_settings от засыпания незавершёнными входами

CODE_PATTERN = r"[A-Za-z0-9_-]{32}"
_CODE_RE = re.compile(CODE_PATTERN)

OK = "ok"
PENDING = "pending"
EXPIRED = "expired"
TAKEN = "taken"
GONE = "gone"


def _now() -> int:
    return int(time.time())


def _key(code: str) -> str:
    return KEY_PREFIX + hashlib.sha256(code.encode()).hexdigest()


def is_valid_code(code: str) -> bool:
    return bool(_CODE_RE.fullmatch(code or ""))


def _parse(raw: str | None) -> dict | None:
    try:
        rec = json.loads(raw or "")
        if not isinstance(rec, dict):
            return None
        rec["exp"] = int(rec["exp"])
        if not isinstance(rec.get("dh"), str):
            return None
        uid = rec.get("uid")
        rec["uid"] = None if uid is None else int(uid)
        return rec
    except (ValueError, KeyError, TypeError):
        return None


async def start_login(dev_hash: str, now_ts: int | None = None) -> str | None:
    """Создать код входа. None — слишком много незавершённых входов."""
    now = _now() if now_ts is None else int(now_ts)
    pending = 0
    for key, val in await db.get_settings_by_prefix(KEY_PREFIX):
        rec = _parse(val)
        if rec is None or now >= rec["exp"]:
            await db.delete_setting(key)
        else:
            pending += 1
    if pending >= MAX_PENDING:
        return None
    code = secrets.token_urlsafe(24)  # 32 символа
    await db.set_setting(_key(code), json.dumps({"dh": dev_hash, "exp": now + TTL_SECONDS, "uid": None}))
    return code


async def confirm_login(code: str, user_id: int, now_ts: int | None = None) -> str:
    """Бот: пользователь нажал «✅ Да, это я». OK / EXPIRED / TAKEN (код уже подтвердил другой)."""
    if not is_valid_code(code):
        return EXPIRED
    now = _now() if now_ts is None else int(now_ts)
    key = _key(code)
    async with db.open_db(row_factory=None) as conn:
        await conn.execute("BEGIN IMMEDIATE")
        try:
            async with conn.execute("SELECT value FROM system_settings WHERE key = ?", (key,)) as cur:
                row = await cur.fetchone()
            rec = _parse(row[0]) if row else None
            if rec is None or now >= rec["exp"]:
                await conn.rollback()
                return EXPIRED
            if rec["uid"] is not None:
                await conn.rollback()
                return OK if rec["uid"] == int(user_id) else TAKEN
            rec["uid"] = int(user_id)
            await conn.execute("UPDATE system_settings SET value = ? WHERE key = ?", (json.dumps(rec), key))
            await conn.commit()
            return OK
        except BaseException:
            await conn.rollback()
            raise


async def cancel_login(code: str) -> None:
    """Бот: пользователь нажал «❌ Это не я» — код больше не сработает."""
    if is_valid_code(code):
        await db.delete_setting(_key(code))


async def poll_login(code: str, dev_hash: str, now_ts: int | None = None) -> tuple[str, int | None]:
    """Приложение: (PENDING, None) — ещё не подтвердили; (OK, user_id) — код погашен;
    (GONE, None) — кода нет, истёк, отменён или запрошен другим телефоном."""
    if not is_valid_code(code):
        return GONE, None
    now = _now() if now_ts is None else int(now_ts)
    key = _key(code)
    async with db.open_db(row_factory=None) as conn:
        await conn.execute("BEGIN IMMEDIATE")
        try:
            async with conn.execute("SELECT value FROM system_settings WHERE key = ?", (key,)) as cur:
                row = await cur.fetchone()
            rec = _parse(row[0]) if row else None
            if rec is None or now >= rec["exp"]:
                if row:
                    await conn.execute("DELETE FROM system_settings WHERE key = ?", (key,))
                    await conn.commit()
                else:
                    await conn.rollback()
                return GONE, None
            if not hmac.compare_digest(rec["dh"], dev_hash):
                await conn.rollback()
                return GONE, None
            if rec["uid"] is None:
                await conn.rollback()
                return PENDING, None
            await conn.execute("DELETE FROM system_settings WHERE key = ?", (key,))
            await conn.commit()
            return OK, rec["uid"]
        except BaseException:
            await conn.rollback()
            raise
