"""Маршруты QR-отметки, согласия и геопозиции филиала."""
import os
import time

from fastapi import APIRouter, Depends

import db
from api.auth import get_current_user
from api.schemas import BranchPointRequest, ConsentRequest, QrCheckinRequest
from core import NotFoundError
from core.permissions import Permission, require_permission
from core.schedules import process_qr_checkin

router = APIRouter(prefix="/api/v1", tags=["qr"])

CONSENT_VERSION = "2026-12-01"


@router.post("/consent")
async def accept_consent(body: ConsentRequest, user=Depends(get_current_user)):
    await db.agree_consent(user["telegram_id"], body.version, int(time.time()))
    return {"ok": True, "version": body.version}


@router.post("/qr/checkin")
async def qr_checkin_endpoint(body: QrCheckinRequest, user=Depends(get_current_user)):
    qr_secret = os.getenv("QR_SECRET_KEY", "").strip()
    ts = body.ts if body.ts is not None else int(time.time())
    return await process_qr_checkin(
        user_id=user["telegram_id"],
        qr_secret=qr_secret,
        payload=body.payload,
        dev_token=body.device_tag,
        ts=ts,
        lat=body.lat,
        lon=body.lon,
        acc=body.acc,
        consent_version=CONSENT_VERSION,
        auto_assign_shift=body.auto_assign_shift,
    )


@router.put("/branches/{branch_id}/point")
async def set_branch_geo_point(branch_id: int, body: BranchPointRequest, user=Depends(get_current_user)):
    require_permission(user, Permission.SET_BRANCH_POINT, target_branch_id=branch_id)
    branch = await db.get_branch(branch_id)
    if not branch:
        raise NotFoundError("Филиал не найден.")
    ts = int(time.time())
    await db.set_branch_point(branch["name"], body.lat, body.lon, ts)
    return {"branch_id": branch_id, "lat": body.lat, "lon": body.lon, "updated_at": ts}
