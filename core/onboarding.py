"""Онбординг, 24-часовые приглашения филиалов и ссылки для управляющих."""
import hashlib
import secrets
import time

import db
from core import ConflictError, InviteInvalidError, NotFoundError, PermissionDeniedError, ValidationDomainError
from core.ai_hooks import DomainEvent, event_bus
from core.permissions import ADMIN_ROLES, Permission, can_access_branch, require_permission

INVITE_TTL_24H = 86_400


def hash_invite_token(raw_token: str) -> str:
    """Храним в БД только SHA-256 хэш токена приглашения."""
    token = (raw_token or "").strip()
    if not token:
        raise ValidationDomainError("Пустой токен приглашения.")
    return hashlib.sha256(f"smena-invite-v1:{token}".encode("utf-8")).hexdigest()


async def create_invite_link(
    actor,
    target_role: str,
    branch_id: int | None = None,
    ttl_seconds: int = INVITE_TTL_24H,
    max_uses: int | None = None,
    note: str = "",
    now_ts: int | None = None,
) -> dict:
    """Создать ссылку-приглашение.

    - branch_admin: создаёт 24-часовые ссылки только для своего филиала (worker/manager).
    - owner/superadmin: создаёт ссылки для любой роли и филиала (включая branch_admin/hr/ops_director).
    """
    if target_role not in db.ALL_ROLES:
        raise ValidationDomainError("Неизвестная целевая роль.")
    if ttl_seconds <= 0 or ttl_seconds > 30 * INVITE_TTL_24H:
        raise ValidationDomainError("Некорректный срок действия ссылки.")
    if max_uses is not None and max_uses < 1:
        raise ValidationDomainError("max_uses должен быть >= 1.")

    if actor["role"] in ADMIN_ROLES:
        require_permission(actor, Permission.CREATE_ADMIN_INVITE)
    else:
        require_permission(actor, Permission.CREATE_BRANCH_INVITE)
        if target_role not in (db.ROLE_WORKER, db.ROLE_MANAGER):
            raise PermissionDeniedError("Управляющий может приглашать только работников и менеджеров.")
        if ttl_seconds > INVITE_TTL_24H:
            raise PermissionDeniedError("Срок приглашения филиала ограничен 24 часами.")
        if branch_id is None:
            branch_id = actor["branch_id"]
        if branch_id is None or not can_access_branch(actor, target_branch_id=branch_id):
            raise PermissionDeniedError("Нельзя создавать приглашение для чужого филиала.")

    if branch_id is not None:
        branch = await db.get_branch(branch_id)
        if not branch or not branch["is_active"]:
            raise NotFoundError("Филиал не найден или неактивен.")

    now = int(time.time()) if now_ts is None else int(now_ts)
    expires_at = now + int(ttl_seconds)
    raw_token = secrets.token_urlsafe(24)
    token_hash = hash_invite_token(raw_token)

    async with db.open_db() as conn:
        cursor = await conn.execute(
            "INSERT INTO invite_links "
            "(token_hash, target_role, branch_id, created_by, created_at, expires_at, max_uses, uses_count, revoked, note) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0, ?)",
            (token_hash, target_role, branch_id, actor["telegram_id"], now, expires_at, max_uses, note.strip()[:120]),
        )
        invite_id = cursor.lastrowid
        await conn.commit()

    return {
        "id": invite_id,
        "token": raw_token,
        "target_role": target_role,
        "branch_id": branch_id,
        "created_at": now,
        "expires_at": expires_at,
        "max_uses": max_uses,
    }


async def revoke_invite_link(actor, invite_id: int) -> bool:
    async with db.open_db() as conn:
        async with conn.execute("SELECT * FROM invite_links WHERE id = ?", (invite_id,)) as cur:
            row = await cur.fetchone()
        if not row:
            raise NotFoundError("Приглашение не найдено.")
        if actor["role"] not in ADMIN_ROLES:
            require_permission(actor, Permission.CREATE_BRANCH_INVITE, target_branch_id=row["branch_id"])
        cursor = await conn.execute("UPDATE invite_links SET revoked = 1 WHERE id = ? AND revoked = 0", (invite_id,))
        await conn.commit()
        return cursor.rowcount == 1


async def redeem_invite_token(
    raw_token: str,
    user_id: int,
    full_name: str,
    position: str,
    new_branch_name: str | None = None,
    new_branch_address: str = "",
    now_ts: int | None = None,
) -> dict:
    """Атомарно активировать приглашение и зарегистрировать пользователя.

    Граница 24ч: строго [created_at, expires_at); при now >= expires_at ссылка недействительна.
    """
    clean_name = (full_name or "").strip()
    clean_pos = (position or "").strip()
    if not clean_name or len(clean_name) > 64:
        raise ValidationDomainError("ФИО должно быть от 1 до 64 символов.")
    if not clean_pos or len(clean_pos) > 64:
        raise ValidationDomainError("Должность должна быть от 1 до 64 символов.")

    token_hash = hash_invite_token(raw_token)
    now = int(time.time()) if now_ts is None else int(now_ts)
    created_branch_id = None

    async with db.open_db() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        try:
            async with conn.execute("SELECT * FROM invite_links WHERE token_hash = ?", (token_hash,)) as cur:
                invite = await cur.fetchone()
            if not invite:
                await conn.rollback()
                raise InviteInvalidError("Ссылка приглашения не найдена.")
            if invite["revoked"]:
                await conn.rollback()
                raise InviteInvalidError("Ссылка приглашения отозвана.")
            if now >= invite["expires_at"]:
                await conn.rollback()
                raise InviteInvalidError("Срок действия ссылки истёк.")
            if invite["max_uses"] is not None and invite["uses_count"] >= invite["max_uses"]:
                await conn.rollback()
                raise InviteInvalidError("Лимит использований ссылки исчерпан.")

            # Уже зарегистрированного (в том числе неактивного) не перезаписываем:
            # иначе ссылка вернула бы доступ уволенному или сменила роль руководителю.
            async with conn.execute("SELECT status FROM users WHERE telegram_id = ?", (user_id,)) as ucur:
                if await ucur.fetchone() is not None:
                    await conn.rollback()
                    raise ConflictError("Вы уже зарегистрированы. Приглашение не нужно.")

            cursor = await conn.execute(
                "UPDATE invite_links SET uses_count = uses_count + 1 "
                "WHERE id = ? AND revoked = 0 AND expires_at > ? AND (max_uses IS NULL OR uses_count < max_uses)",
                (invite["id"], now),
            )
            if cursor.rowcount != 1:
                await conn.rollback()
                raise InviteInvalidError("Приглашение уже использовано или устарело.")

            branch_id = invite["branch_id"]
            branch_name = db.NO_BRANCH
            branch_code = db.NO_BRANCH_CODE

            if branch_id is not None:
                async with conn.execute(
                    "SELECT id, name, branch_code, is_active FROM branches WHERE id = ?",
                    (branch_id,),
                ) as bcur:
                    brow = await bcur.fetchone()
                if not brow or not brow["is_active"]:
                    await conn.rollback()
                    raise InviteInvalidError("Филиал приглашения неактивен.")
                branch_name = brow["name"]
                branch_code = brow["branch_code"] or db.NO_BRANCH_CODE
            elif invite["target_role"] == db.ROLE_BRANCH_ADMIN and new_branch_name:
                bname = new_branch_name.strip()
                if not bname or len(bname) > 64:
                    await conn.rollback()
                    raise ValidationDomainError("Название филиала от 1 до 64 символов.")
                async with conn.execute("SELECT id FROM branches WHERE name = ?", (bname,)) as bcur:
                    existing_b = await bcur.fetchone()
                if existing_b:
                    await conn.rollback()
                    raise ConflictError("Филиал с таким названием уже существует.")
                async with conn.execute("SELECT code, branch_code FROM branches") as ccur:
                    b_rows = await ccur.fetchall()
                codes = {r[0] for r in b_rows}
                bcodes = {r[1] for r in b_rows if r[1]}
                bcode = db._slugify_branch(bname, codes)
                branch_code = db.generate_branch_code(bname, bcodes)
                b_insert = await conn.execute(
                    "INSERT INTO branches (code, branch_code, name, address, info_json, is_active, created_at) "
                    "VALUES (?, ?, ?, ?, '{}', 1, ?)",
                    (bcode, branch_code, bname, new_branch_address.strip(), now),
                )
                branch_id = b_insert.lastrowid
                created_branch_id = branch_id
                branch_name = bname

            async with conn.execute("SELECT employee_code FROM users WHERE employee_code != ''") as ecur:
                existing_emp_codes = {r[0] for r in await ecur.fetchall()}
            emp_code = db.generate_employee_code(now, clean_name, branch_code, clean_pos, existing_emp_codes)

            await conn.execute(
                "INSERT INTO users "
                "(telegram_id, full_name, branch, position, role, status, branch_id, created_at, employee_code) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    user_id,
                    clean_name,
                    branch_name,
                    clean_pos,
                    invite["target_role"],
                    db.USER_ACTIVE,
                    branch_id,
                    now,
                    emp_code,
                ),
            )
            await conn.commit()
        except BaseException:
            await conn.rollback()
            raise

    await event_bus.publish(
        DomainEvent(
            event_type="UserRegistered",
            actor_id=user_id,
            branch_id=branch_id,
            payload={
                "role": invite["target_role"],
                "invite_id": invite["id"],
                "created_branch_id": created_branch_id,
            },
            created_at=now,
        )
    )
    user = await db.get_user(user_id)
    return dict(user)


async def setup_branch_by_admin(
    actor,
    branch_id: int,
    name: str | None = None,
    address: str | None = None,
    lat: float | None = None,
    lon: float | None = None,
    info_json: str | None = None,
    now_ts: int | None = None,
) -> dict:
    """Настройка филиала управляющим (или владельцем/администратором)."""
    require_permission(actor, Permission.EDIT_BRANCH_INFO, target_branch_id=branch_id)
    branch = await db.get_branch(branch_id)
    if not branch:
        raise NotFoundError("Филиал не найден.")
    if name is not None and (not name.strip() or len(name.strip()) > 64):
        raise ValidationDomainError("Название филиала от 1 до 64 символов.")
    await db.update_branch(branch_id, name=name, address=address, info_json=info_json)
    updated = await db.get_branch(branch_id)
    if lat is not None and lon is not None:
        import geo

        if not geo.valid_point(lat, lon):
            raise ValidationDomainError("Некорректные координаты точки филиала.")
        ts = int(time.time()) if now_ts is None else int(now_ts)
        await db.set_branch_point(updated["name"], float(lat), float(lon), ts)
    return dict(updated)
