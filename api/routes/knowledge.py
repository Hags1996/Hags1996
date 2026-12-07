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

router = APIRouter(prefix="/api/v1", tags=["knowledge"])
_assistant = DefaultKnowledgeAssistant()


@router.get("/knowledge")
async def get_knowledge(
    category: str | None = Query(default=None, max_length=32),
    branch_id: int | None = Query(default=None, gt=0),
    user=Depends(get_current_user),
):
    await seed_default_knowledge()
    eff_branch = branch_id if branch_id is not None else user["branch_id"]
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
    await seed_default_knowledge()
    eff_branch = body.branch_id if body.branch_id is not None else user["branch_id"]
    answer = await _assistant.answer_onboarding_question(user["telegram_id"], eff_branch, body.question)
    return {"answer": answer}
