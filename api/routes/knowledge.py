"""Маршруты базы знаний, чек-листов и порта ИИ-ассистента."""
from fastapi import APIRouter, Depends, Query

import shifts
from api.auth import get_current_user
from api.schemas import (
    AssistantAskRequest,
    ChecklistCompleteRequest,
    IsoDateStr,
    KnowledgeCreateRequest,
)
from core.ai_hooks import DefaultKnowledgeAssistant
from core.knowledge import (
    complete_checklist_item,
    create_knowledge_item,
    get_checklist_with_status,
    list_knowledge,
    seed_default_knowledge,
)
from core.permissions import Permission, require_permission

router = APIRouter(prefix="/api/v1", tags=["knowledge"])
_assistant = DefaultKnowledgeAssistant()


def _knowledge_branch(user, requested_branch_id: int | None) -> int | None:
    """Branch whose knowledge the user reads: their own by default.

    A requested branch must pass can_access_branch: own branch, or any branch
    for network-wide roles. Otherwise PermissionDeniedError -> 403.
    """
    require_permission(user, Permission.VIEW_KNOWLEDGE, target_branch_id=requested_branch_id)
    return user["branch_id"] if requested_branch_id is None else requested_branch_id


@router.get("/knowledge")
async def get_knowledge(
    category: str | None = Query(default=None, max_length=32),
    branch_id: int | None = Query(default=None, gt=0),
    user=Depends(get_current_user),
):
    eff_branch = _knowledge_branch(user, branch_id)
    await seed_default_knowledge()
    items = await list_knowledge(category=category, branch_id=eff_branch)
    return {"items": items}


@router.post("/knowledge", status_code=201)
async def add_knowledge(body: KnowledgeCreateRequest, user=Depends(get_current_user)):
    return await create_knowledge_item(
        user,
        category=body.category,
        title=body.title,
        content=body.content,
        branch_id=body.branch_id,
        order_index=body.order_index,
    )


@router.get("/checklists")
async def get_checklists(
    date_str: IsoDateStr | None = None,
    user=Depends(get_current_user),
):
    await seed_default_knowledge()
    d = date_str or shifts._today().isoformat()
    items = await get_checklist_with_status(user, user["branch_id"], d)
    return {"date_str": d, "items": items}


@router.post("/checklists/{item_id}/complete")
async def complete_checklist(
    item_id: int,
    body: ChecklistCompleteRequest,
    user=Depends(get_current_user),
):
    return await complete_checklist_item(user, item_id=item_id, date_str=body.date_str, notes=body.notes)


@router.post("/assistant/ask")
async def ask_assistant(body: AssistantAskRequest, user=Depends(get_current_user)):
    eff_branch = _knowledge_branch(user, body.branch_id)
    await seed_default_knowledge()
    answer = await _assistant.answer_onboarding_question(user["telegram_id"], eff_branch, body.question)
    return {"answer": answer}
