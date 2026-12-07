"""Маршруты аналитики: личный план/бонус/медиана, команда менеджера, лидерборд, ФОТ и сеть."""
from datetime import timedelta

from fastapi import APIRouter, Depends, Query

import shifts
from api.auth import get_current_user
from api.schemas import (
    BranchRevenueRequest,
    IsoDateStr,
    MonthStr,
    SalesActualUpdateRequest,
    SalesPlanUpsertRequest,
)
from core.analytics import (
    calculate_weekly_leaderboard,
    get_manager_team_efficiency,
    get_network_analytics,
    get_worker_compensation_overview,
    record_branch_revenue,
    set_sales_plan,
    update_sales_actual,
)

router = APIRouter(prefix="/api/v1/analytics", tags=["analytics"])


@router.get("/me/compensation")
async def my_compensation(
    month: MonthStr | None = None,
    user=Depends(get_current_user),
):
    period_month = month or shifts._today().isoformat()[:7]
    return await get_worker_compensation_overview(user, user["telegram_id"], period_month)


@router.put("/me/sales-plan")
async def set_my_sales_plan(body: SalesPlanUpsertRequest, user=Depends(get_current_user)):
    return await set_sales_plan(
        user,
        user_id=user["telegram_id"],
        period_month=body.period_month,
        target_amount=body.target_amount,
        actual_amount=body.actual_amount,
    )


@router.put("/sales-actual")
async def set_employee_sales_actual(body: SalesActualUpdateRequest, user=Depends(get_current_user)):
    return await update_sales_actual(
        user,
        user_id=body.user_id,
        period_month=body.period_month,
        actual_amount=body.actual_amount,
    )


@router.get("/branches/{branch_id}/leaderboard")
async def branch_leaderboard(
    branch_id: int,
    week_start: IsoDateStr | None = None,
    top1_bonus: int = Query(default=15_000, ge=0, le=1_000_000),
    user=Depends(get_current_user),
):
    today = shifts._today()
    ws = week_start or (today - timedelta(days=today.weekday())).isoformat()
    return await calculate_weekly_leaderboard(user, branch_id, ws, top1_bonus_amount=top1_bonus)


@router.get("/manager/team")
async def manager_team_efficiency(
    month: MonthStr | None = None,
    manager_id: int | None = Query(default=None, gt=0),
    user=Depends(get_current_user),
):
    period_month = month or shifts._today().isoformat()[:7]
    target_mgr = manager_id or user["telegram_id"]
    return await get_manager_team_efficiency(user, target_mgr, period_month)


@router.post("/branches/{branch_id}/revenue", status_code=201)
async def add_branch_revenue(
    branch_id: int,
    body: BranchRevenueRequest,
    user=Depends(get_current_user),
):
    return await record_branch_revenue(
        user,
        branch_id=branch_id,
        date_str=body.date_str,
        revenue_amount=body.revenue_amount,
        hour_slot=body.hour_slot,
    )


@router.get("/network")
async def network_analytics(
    date_from: IsoDateStr | None = None,
    date_to: IsoDateStr | None = None,
    month: MonthStr | None = None,
    fot_threshold_pct: float = Query(default=35.0, gt=0.0, le=100.0),
    user=Depends(get_current_user),
):
    today = shifts._today()
    period_month = month or today.isoformat()[:7]
    d_from = date_from or f"{period_month}-01"
    d_to = date_to or today.isoformat()
    return await get_network_analytics(
        user,
        date_from=d_from,
        date_to=d_to,
        period_month=period_month,
        fot_threshold_pct=fot_threshold_pct,
    )
