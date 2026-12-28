"""Маршруты управления филиалами, приглашениями и статусами/ролями сотрудников."""
import time

from fastapi import APIRouter, Depends

import db
from api.auth import get_current_user
from api.schemas import (
    BranchCreateRequest,
    BranchUpdateRequest,
    InviteCreateRequest,
    UserRoleUpdateRequest,
    UserStatusUpdateRequest,
)
from core import ConflictError, NotFoundError, PermissionDeniedError
from core.onboarding import create_invite_link, revoke_invite_link, setup_branch_by_admin
from core.permissions import Permission, can_change_user_status, require_permission

router = APIRouter(prefix="/api/v1", tags=["branches"])


@router.get("/branches")
async def get_branches(user=Depends(get_current_user)):
    rows = await db.list_branches(active_only=True)
    return {"branches": [dict(r) for r in rows]}


@router.post("/branches", status_code=201)
async def create_branch_endpoint(body: BranchCreateRequest, user=Depends(get_current_user)):
    require_permission(user, Permission.MANAGE_ALL_BRANCHES)
    existing = await db.get_branch_by_name(body.name)
    if existing:
        raise ConflictError("Филиал с таким названием уже существует.")
    if body.branch_code and await db.get_branch_by_branch_code(body.branch_code):
        raise ConflictError("Филиал с таким 6-символьным кодом уже существует.")
    bid = await db.create_branch(
        body.name,
        address=body.address,
        created_at=int(time.time()),
        branch_code=body.branch_code,
    )
    return dict(await db.get_branch(bid))


@router.patch("/branches/{branch_id}")
async def update_branch_endpoint(branch_id: int, body: BranchUpdateRequest, user=Depends(get_current_user)):
    return await setup_branch_by_admin(
        user,
        branch_id=branch_id,
        name=body.name,
        address=body.address,
        lat=body.lat,
        lon=body.lon,
    )


@router.post("/invites", status_code=201)
async def create_invite_endpoint(body: InviteCreateRequest, user=Depends(get_current_user)):
    return await create_invite_link(
        user,
        target_role=body.target_role,
        branch_id=body.branch_id,
        ttl_seconds=body.ttl_seconds,
        max_uses=body.max_uses,
        note=body.note,
    )


@router.delete("/invites/{invite_id}")
async def revoke_invite_endpoint(invite_id: int, user=Depends(get_current_user)):
    ok = await revoke_invite_link(user, invite_id)
    return {"revoked": ok}


@router.post("/users/{target_user_id}/unbind-device")
async def unbind_user_device(target_user_id: int, user=Depends(get_current_user)):
    target = await db.get_user(target_user_id)
    if not target:
        raise NotFoundError("Сотрудник не найден.")
    require_permission(
        user,
        Permission.UNBIND_BRANCH_DEVICE,
        target_branch_id=target["branch_id"],
        target_branch_name=target["branch"],
    )
    await db.unbind_device(target_user_id)
    return {"ok": True}


@router.post("/users/{target_user_id}/status")
async def change_user_status(target_user_id: int, body: UserStatusUpdateRequest, user=Depends(get_current_user)):
    target = await db.get_user(target_user_id)
    if not target:
        raise NotFoundError("Сотрудник не найден.")
    if not can_change_user_status(user, target):
        raise PermissionDeniedError("Недостаточно прав для смены статуса сотрудника.")
    if body.active:
        ok = await db.activate_user(target_user_id)
        if not ok:
            raise ConflictError("Сотрудник не был неактивен.")
        return {"ok": True, "status": db.USER_ACTIVE}
    closed = await db.deactivate_user(target_user_id)
    if closed is None:
        raise ConflictError("Не удалось деактивировать пользователя.")
    return {"ok": True, "status": db.USER_INACTIVE, "closed_requests": closed}


@router.post("/users/{target_user_id}/role")
async def change_user_role(target_user_id: int, body: UserRoleUpdateRequest, user=Depends(get_current_user)):
    require_permission(user, Permission.MANAGE_ROLES)
    target = await db.get_user(target_user_id)
    if not target:
        raise NotFoundError("Пользователь не найден.")
    if body.role == db.ROLE_SUPERADMIN and target["role"] != db.ROLE_SUPERADMIN:
        if await db.count_superadmins() >= 2:
            raise ConflictError("Достигнут лимит: максимум 2 суперадминистратора.")
    if target["role"] == db.ROLE_SUPERADMIN and body.role != db.ROLE_SUPERADMIN:
        if await db.count_superadmins(active_only=True) <= 1:
            raise ConflictError("Нельзя снять роль последнего активного суперадминистратора.")
    await db.update_user_role(target_user_id, body.role)
    return {"ok": True, "role": body.role}
