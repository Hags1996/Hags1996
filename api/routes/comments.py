"""Маршруты комментариев к сменам/дням и @упоминаний."""
from fastapi import APIRouter, Depends, Query

from api.auth import get_current_user
from api.schemas import CommentCreateRequest, IsoDateStr
from core.comments import create_comment, list_comments

router = APIRouter(prefix="/api/v1", tags=["comments"])


@router.get("/branches/{branch_id}/comments")
async def get_branch_comments(
    branch_id: int,
    date_from: IsoDateStr,
    date_to: IsoDateStr,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    user=Depends(get_current_user),
):
    items = await list_comments(user, branch_id, date_from, date_to, limit=limit, offset=offset)
    return {"comments": items}


@router.post("/branches/{branch_id}/comments", status_code=201)
async def post_branch_comment(
    branch_id: int,
    body: CommentCreateRequest,
    user=Depends(get_current_user),
):
    return await create_comment(
        user,
        branch_id=branch_id,
        target_date=body.target_date,
        body=body.body,
        shift_id=body.shift_id,
        mentioned_user_ids=body.mentioned_user_ids,
    )
