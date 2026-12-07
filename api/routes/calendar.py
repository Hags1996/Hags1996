"""Маршруты гибридного календаря, расписания филиала и заявок."""
from datetime import date, timedelta

from fastapi import APIRouter, Depends, Query

import db
import shifts
from api.auth import get_current_user
from api.schemas import (
    IsoDateStr,
    RequestDecisionRequest,
    ShiftAssignRequest,
    ShiftRequestCreate,
)
from core import NotFoundError
from core.permissions import Permission, require_permission
from core.schedules import (
    create_shift_requests,
    decide_shift_request,
    get_hybrid_calendar,
    set_employee_shift,
)

router = APIRouter(prefix="/api/v1", tags=["calendar"])


@router.get("/calendar/me")
async def my_hybrid_calendar(
    date_from: IsoDateStr | None = None,
    date_to: IsoDateStr | None = None,
    user=Depends(get_current_user),
):
    today = shifts._today()
    d_from = date_from or (today - timedelta(days=30)).isoformat()
    d_to = date_to or (today + timedelta(days=45)).isoformat()
    return await get_hybrid_calendar(user, user["telegram_id"], d_from, d_to, today=today)


@router.get("/branches/{branch_id}/schedule")
async def branch_schedule(
    branch_id: int,
    date_from: IsoDateStr | None = None,
    date_to: IsoDateStr | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    user=Depends(get_current_user),
):
    require_permission(user, Permission.VIEW_BRANCH_SCHEDULE, target_branch_id=branch_id)
    branch = await db.get_branch(branch_id)
    if not branch:
        raise NotFoundError("Филиал не найден.")
    today = shifts._today()
    d_from = date_from or today.isoformat()
    d_to = date_to or (today + timedelta(days=13)).isoformat()
    employees = await db.get_branch_schedule(branch["name"], d_from, d_to)
    total = len(employees)
    return {
        "branch_id": branch_id,
        "branch_name": branch["name"],
        "date_from": d_from,
        "date_to": d_to,
        "total": total,
        "limit": limit,
        "offset": offset,
        "employees": employees[offset : offset + limit],
    }


@router.post("/requests", status_code=201)
async def submit_shift_request(body: ShiftRequestCreate, user=Depends(get_current_user)):
    ids = await create_shift_requests(user, body.dates, body.desired_time)
    return {"request_ids": ids, "count": len(ids)}


@router.get("/branches/{branch_id}/requests")
async def list_branch_pending_requests(branch_id: int, user=Depends(get_current_user)):
    require_permission(user, Permission.APPROVE_SHIFT_REQUEST, target_branch_id=branch_id)
    branch = await db.get_branch(branch_id)
    if not branch:
        raise NotFoundError("Филиал не найден.")
    rows = await db.get_pending_requests(branch["name"])
    return {"requests": [dict(r) for r in rows]}


@router.post("/requests/{req_id}/decide")
async def decide_request_endpoint(req_id: int, body: RequestDecisionRequest, user=Depends(get_current_user)):
    req = await decide_shift_request(user, req_id, body.approve)
    return {"request": req}


@router.put("/schedule")
async def assign_shift(body: ShiftAssignRequest, user=Depends(get_current_user)):
    superseded = await set_employee_shift(user, body.user_id, body.date_str, body.shift_time)
    return {"ok": True, "superseded_requests": superseded}
