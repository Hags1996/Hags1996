"""Маршруты HR: штатное расписание (ставки/бонусы) и автотабель."""
from fastapi import APIRouter, Depends, Query

from api.auth import get_current_user
from api.schemas import (
    IsoDateStr,
    StaffingRateRequest,
    TimesheetGenerateRequest,
    TimesheetUpdateRequest,
)
from core.hr import (
    adjust_or_verify_timesheet,
    generate_timesheets,
    get_staffing_rates,
    list_timesheets,
    set_staffing_rate,
)

router = APIRouter(prefix="/api/v1/hr", tags=["hr"])


@router.get("/staffing")
async def list_staffing(
    branch_id: int | None = Query(default=None, gt=0),
    user_id: int | None = Query(default=None, gt=0),
    user=Depends(get_current_user),
):
    rows = await get_staffing_rates(user, branch_id=branch_id, user_id=user_id)
    return {"rates": rows}


@router.put("/staffing/{target_user_id}")
async def upsert_staffing_rate(
    target_user_id: int,
    body: StaffingRateRequest,
    user=Depends(get_current_user),
):
    return await set_staffing_rate(
        user,
        user_id=target_user_id,
        salary_type=body.salary_type,
        base_rate=body.base_rate,
        bonus_percent_bp=body.bonus_percent_bp,
        effective_from=body.effective_from,
    )


@router.post("/timesheets/generate")
async def generate_branch_timesheets(body: TimesheetGenerateRequest, user=Depends(get_current_user)):
    rows = await generate_timesheets(
        user,
        branch_id=body.branch_id,
        date_from=body.date_from,
        date_to=body.date_to,
        overwrite_auto=body.overwrite_auto,
    )
    return {"timesheets": rows}


@router.get("/timesheets")
async def get_timesheets(
    branch_id: int | None = Query(default=None, gt=0),
    date_from: IsoDateStr | None = None,
    date_to: IsoDateStr | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    user=Depends(get_current_user),
):
    rows = await list_timesheets(
        user,
        branch_id=branch_id,
        date_from=date_from,
        date_to=date_to,
        limit=limit,
        offset=offset,
    )
    return {"timesheets": rows}


@router.patch("/timesheets/{timesheet_id}")
async def update_timesheet(
    timesheet_id: int,
    body: TimesheetUpdateRequest,
    user=Depends(get_current_user),
):
    return await adjust_or_verify_timesheet(
        user,
        timesheet_id=timesheet_id,
        status=body.status,
        actual_minutes=body.actual_minutes,
        late_minutes=body.late_minutes,
        accrued_pay=body.accrued_pay,
    )
