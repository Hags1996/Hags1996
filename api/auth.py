"""Аутентификация JWT, верификация Telegram initData, привязка устройства (dev_hash) и ротация refresh-токенов."""
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from urllib.parse import parse_qsl

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
import jwt

import db
from api.schemas import (
    AppLoginPollRequest,
    AppLoginStartRequest,
    AppLoginStartResponse,
    InviteRedeemRequest,
    LogoutRequest,
    RefreshRequest,
    TelegramAuthRequest,
    TokenPairResponse,
    UserDto,
)
from core import InviteInvalidError, ValidationDomainError
from core import app_login
from core.onboarding import redeem_invite_token

logger = logging.getLogger(__name__)

ACCESS_TTL_SECONDS = 900
REFRESH_TTL_SECONDS = 30 * 86_400

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])
_bearer = HTTPBearer(auto_error=False)


def get_jwt_secret() -> str:
    secret = os.getenv("API_JWT_SECRET", "").strip()
    if not secret:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Сервис авторизации не настроен (API_JWT_SECRET).",
        )
    return secret


def get_qr_secret() -> str:
    return os.getenv("QR_SECRET_KEY", "").strip()


def compute_device_hash(device_tag: str) -> str:
    key = get_qr_secret() or get_jwt_secret()
    return hmac.new(key.encode("utf-8"), device_tag.encode("utf-8"), hashlib.sha256).hexdigest()


def _user_dto(row) -> UserDto:
    return UserDto(
        telegram_id=row["telegram_id"],
        full_name=row["full_name"],
        branch=row["branch"],
        branch_id=row["branch_id"],
        position=row["position"],
        role=row["role"],
        status=row["status"],
        employee_code=row["employee_code"] or "",
    )


def issue_access_token(user_id: int, role: str, dev_hash: str, now_ts: int | None = None) -> str:
    now = int(time.time()) if now_ts is None else int(now_ts)
    payload = {
        "sub": str(user_id),
        "role": role,
        "dh": dev_hash,
        "typ": "access",
        "iat": now,
        "exp": now + ACCESS_TTL_SECONDS,
    }
    return jwt.encode(payload, get_jwt_secret(), algorithm="HS256")


async def issue_token_pair(user_row, dev_hash: str, now_ts: int | None = None) -> TokenPairResponse:
    now = int(time.time()) if now_ts is None else int(now_ts)
    jti = secrets.token_urlsafe(18)
    refresh_exp = now + REFRESH_TTL_SECONDS
    refresh_payload = {
        "sub": str(user_row["telegram_id"]),
        "jti": jti,
        "dh": dev_hash,
        "typ": "refresh",
        "iat": now,
        "exp": refresh_exp,
    }
    refresh_token = jwt.encode(refresh_payload, get_jwt_secret(), algorithm="HS256")
    async with db.open_db() as conn:
        await conn.execute(
            "INSERT INTO refresh_tokens (jti, user_id, dev_hash, expires_at, revoked, created_at) "
            "VALUES (?, ?, ?, ?, 0, ?)",
            (jti, user_row["telegram_id"], dev_hash, refresh_exp, now),
        )
        await conn.commit()

    access_token = issue_access_token(user_row["telegram_id"], user_row["role"], dev_hash, now_ts=now)
    return TokenPairResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        expires_in=ACCESS_TTL_SECONDS,
        user=_user_dto(user_row),
    )


def verify_telegram_init_data(init_data: str, bot_token: str, max_age_sec: int = 86_400, now_ts: int | None = None) -> int:
    """Проверка подписи Telegram WebApp initData (HMAC-SHA256 по спецификации Telegram)."""
    if not bot_token:
        raise HTTPException(status_code=503, detail="BOT_TOKEN не настроен.")
    pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = pairs.pop("hash", "")
    if not received_hash:
        raise HTTPException(status_code=401, detail="Отсутствует подпись initData.")
    auth_date_raw = pairs.get("auth_date", "0")
    if not auth_date_raw.isdigit():
        raise HTTPException(status_code=401, detail="Некорректная дата авторизации.")
    now = int(time.time()) if now_ts is None else int(now_ts)
    if abs(now - int(auth_date_raw)) > max_age_sec:
        raise HTTPException(status_code=401, detail="Срок initData истёк.")

    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    expected_hash = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected_hash, received_hash):
        raise HTTPException(status_code=401, detail="Неверная подпись initData.")
    try:
        user_obj = json.loads(pairs.get("user", "{}"))
        return int(user_obj["id"])
    except (ValueError, KeyError, TypeError) as exc:
        raise HTTPException(status_code=401, detail="Некорректный пользователь в initData.") from exc


async def get_current_user(credentials: HTTPAuthorizationCredentials | None = Depends(_bearer)):
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(status_code=401, detail="Требуется Bearer-токен.")
    try:
        payload = jwt.decode(credentials.credentials, get_jwt_secret(), algorithms=["HS256"])
    except jwt.PyJWTError as exc:
        raise HTTPException(status_code=401, detail="Токен недействителен или истёк.") from exc

    if payload.get("typ") != "access" or "sub" not in payload or "dh" not in payload:
        raise HTTPException(status_code=401, detail="Неверный тип токена.")

    try:
        user_id = int(payload["sub"])
    except ValueError as exc:
        raise HTTPException(status_code=401, detail="Некорректный идентификатор в токене.") from exc

    user = await db.get_user(user_id)
    if not user:
        raise HTTPException(status_code=401, detail="Пользователь не найден.")
    if user["status"] != db.USER_ACTIVE:
        raise HTTPException(status_code=403, detail="Доступ пользователя закрыт или ожидает подтверждения.")

    device = await db.get_device(user_id)
    if device is not None and device["dev_hash"] != payload["dh"]:
        raise HTTPException(status_code=403, detail="Устройство сброшено или не совпадает с привязанным.")

    return user


@router.post("/invite", response_model=TokenPairResponse, status_code=201)
async def register_via_invite(body: InviteRedeemRequest):
    user_id = verify_telegram_init_data(body.init_data, os.getenv("BOT_TOKEN", "").strip())
    now = int(time.time())
    user_dict = await redeem_invite_token(
        body.token,
        user_id,
        body.full_name,
        body.position,
        new_branch_name=body.new_branch_name,
        new_branch_address=body.new_branch_address,
        now_ts=now,
    )

    dev_hash = compute_device_hash(body.device_tag)
    if not await db.bind_device(user_id, dev_hash, now):
        raise HTTPException(status_code=403, detail="Аккаунт уже привязан к другому телефону.")

    user_row = await db.get_user(user_dict["telegram_id"])
    return await issue_token_pair(user_row, dev_hash, now_ts=now)


@router.post("/login/start", response_model=AppLoginStartResponse, status_code=201)
async def app_login_start(body: AppLoginStartRequest):
    """Шаг 1 входа через бота: код и ссылка t.me/<бот>?start=login_<код> (5 минут)."""
    dev_hash = compute_device_hash(body.device_tag)
    code = await app_login.start_login(dev_hash)
    if code is None:
        raise HTTPException(status_code=429, detail="Слишком много незавершённых входов, попробуйте позже.")
    start_param = app_login.START_PREFIX + code
    username = os.getenv("BOT_USERNAME", "").strip().lstrip("@")
    link = f"https://t.me/{username}?start={start_param}" if username else None
    return AppLoginStartResponse(code=code, start_param=start_param, link=link, expires_in=app_login.TTL_SECONDS)


@router.post(
    "/login/poll",
    response_model=TokenPairResponse,
    responses={202: {"description": "Ещё не подтверждено в боте"}, 410: {"description": "Код недействителен"}},
)
async def app_login_poll(body: AppLoginPollRequest):
    """Шаг 3: приложение опрашивает код. 202 — ждём «✅ Да» в боте, 200 — токены, 410 — начать заново."""
    dev_hash = compute_device_hash(body.device_tag)
    result, user_id = await app_login.poll_login(body.code, dev_hash)
    if result == app_login.PENDING:
        return JSONResponse(status_code=202, content={"status": "pending"})
    if result != app_login.OK or user_id is None:
        raise HTTPException(status_code=410, detail="Код входа недействителен или истёк. Начните вход заново.")
    user = await db.get_user(user_id)
    if not user:
        raise HTTPException(status_code=401, detail="Пользователь не зарегистрирован.")
    if user["status"] != db.USER_ACTIVE:
        raise HTTPException(status_code=403, detail="Доступ пользователя неактивен.")
    now = int(time.time())
    if not await db.bind_device(user_id, dev_hash, now):
        raise HTTPException(status_code=403, detail="Вход возможен только с привязанного телефона.")
    return await issue_token_pair(user, dev_hash, now_ts=now)


@router.post("/telegram", response_model=TokenPairResponse)
async def login_with_telegram_init_data(body: TelegramAuthRequest):
    bot_token = os.getenv("BOT_TOKEN", "").strip()
    user_id = verify_telegram_init_data(body.init_data, bot_token)
    user = await db.get_user(user_id)
    if not user:
        raise HTTPException(status_code=401, detail="Пользователь не зарегистрирован.")
    if user["status"] != db.USER_ACTIVE:
        raise HTTPException(status_code=403, detail="Доступ пользователя неактивен.")

    now = int(time.time())
    dev_hash = compute_device_hash(body.device_tag)
    if not await db.bind_device(user_id, dev_hash, now):
        raise HTTPException(status_code=403, detail="Вход возможен только с привязанного телефона.")

    return await issue_token_pair(user, dev_hash, now_ts=now)


@router.post("/refresh", response_model=TokenPairResponse)
async def refresh_session(body: RefreshRequest):
    try:
        payload = jwt.decode(body.refresh_token, get_jwt_secret(), algorithms=["HS256"])
    except jwt.PyJWTError as exc:
        raise HTTPException(status_code=401, detail="Refresh-токен недействителен.") from exc

    if payload.get("typ") != "refresh" or "jti" not in payload or "sub" not in payload:
        raise HTTPException(status_code=401, detail="Неверный формат refresh-токена.")

    user_id = int(payload["sub"])
    dev_hash = compute_device_hash(body.device_tag)
    if payload.get("dh") != dev_hash:
        raise HTTPException(status_code=403, detail="Несовпадение устройства.")

    now = int(time.time())
    async with db.open_db() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        try:
            cur = await conn.execute(
                "UPDATE refresh_tokens SET revoked = 1 "
                "WHERE jti = ? AND user_id = ? AND dev_hash = ? AND revoked = 0 AND expires_at > ?",
                (payload["jti"], user_id, dev_hash, now),
            )
            if cur.rowcount != 1:
                await conn.rollback()
                raise HTTPException(status_code=401, detail="Refresh-токен отозван или уже использован.")
            await conn.commit()
        except BaseException:
            await conn.rollback()
            raise

    user = await db.get_user(user_id)
    if not user or user["status"] != db.USER_ACTIVE:
        raise HTTPException(status_code=403, detail="Пользователь неактивен.")
    device = await db.get_device(user_id)
    if device is not None and device["dev_hash"] != dev_hash:
        raise HTTPException(status_code=403, detail="Устройство сброшено.")

    return await issue_token_pair(user, dev_hash, now_ts=now)


@router.post("/logout")
async def logout(body: LogoutRequest, user=Depends(get_current_user)):
    try:
        payload = jwt.decode(body.refresh_token, get_jwt_secret(), algorithms=["HS256"])
    except jwt.PyJWTError:
        return {"ok": True}
    if payload.get("jti") and str(user["telegram_id"]) == str(payload.get("sub")):
        async with db.open_db() as conn:
            await conn.execute(
                "UPDATE refresh_tokens SET revoked = 1 WHERE jti = ? AND user_id = ?",
                (payload["jti"], user["telegram_id"]),
            )
            await conn.commit()
    return {"ok": True}
