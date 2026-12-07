"""Маршрут Live Status: кто сейчас на смене."""
from datetime import datetime

from fastapi import APIRouter, Depends, Query

from api.auth import get_current_user
from core.schedules import get_live_status

router = APIRouter(prefix="/api/v1", tags=["live"])


@router.get("/branches/{branch_id}/live")
async def branch_live_status(
    branch_id: int,
    at_ts: int | None = Query(default=None, gt=0),
    user=Depends(get_current_user),
):
    now_dt = datetime.fromtimestamp(at_ts) if at_ts is not None else datetime.now()
    return await get_live_status(user, branch_id, now_dt=now_dt)
