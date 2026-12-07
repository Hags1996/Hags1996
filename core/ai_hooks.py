"""Событийная шина и интерфейсы для будущего подключения корпоративного ИИ-наставника."""
from dataclasses import dataclass, field
import json
import logging
import time
from typing import Awaitable, Callable, Protocol, runtime_checkable

import db

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class DomainEvent:
    event_type: str
    actor_id: int | None
    branch_id: int | None
    payload: dict = field(default_factory=dict)
    created_at: int = field(default_factory=lambda: int(time.time()))


EventSubscriber = Callable[[DomainEvent], Awaitable[None]]


class DomainEventBus:
    """Асинхронная шина доменных событий с персистентной записью в audit_events."""

    def __init__(self):
        self._subscribers: dict[str, list[EventSubscriber]] = {}

    def subscribe(self, event_type: str, handler: EventSubscriber):
        self._subscribers.setdefault(event_type, []).append(handler)

    def clear_subscribers(self):
        self._subscribers.clear()

    async def publish(self, event: DomainEvent, persist: bool = True):
        if persist:
            await db.log_audit_event(
                event.event_type,
                event.actor_id,
                event.branch_id,
                json.dumps(event.payload, ensure_ascii=False, separators=(",", ":")),
                event.created_at,
            )
        handlers = list(self._subscribers.get(event.event_type, ())) + list(self._subscribers.get("*", ()))
        for handler in handlers:
            try:
                await handler(event)
            except Exception as exc:
                logger.warning("ai_hooks: обработчик события %s завершился ошибкой (%s)", event.event_type, type(exc).__name__)


event_bus = DomainEventBus()


@runtime_checkable
class TrainingAssistantPort(Protocol):
    """Порт будущего корпоративного ИИ-наставника (обучение сервису, стажёрам и чек-листам)."""

    async def answer_onboarding_question(self, user_id: int, branch_id: int | None, question: str) -> str:
        ...

    async def guide_checklist_step(self, user_id: int, item_id: int, context: dict) -> dict:
        ...

    async def summarize_shift_coaching(self, user_id: int, recent_events: list[DomainEvent]) -> str:
        ...


class DefaultKnowledgeAssistant:
    """Детерминированная базовая реализация порта ассистента поверх knowledge_items."""

    async def answer_onboarding_question(self, user_id: int, branch_id: int | None, question: str) -> str:
        q = (question or "").strip().lower()
        async with db.open_db() as conn:
            async with conn.execute(
                "SELECT title, content, category FROM knowledge_items "
                "WHERE is_active = 1 AND (branch_id IS NULL OR branch_id = ?) "
                "ORDER BY order_index, id",
                (branch_id,),
            ) as cursor:
                rows = await cursor.fetchall()
        if not rows:
            return "База знаний пока пуста. Обратитесь к управляющему филиала."
        if not q:
            return f"{rows[0]['title']}: {rows[0]['content']}"
        tokens = [t for t in q.split() if len(t) >= 2]
        best_row = rows[0]
        best_score = -1
        for r in rows:
            haystack = f"{r['title']} {r['content']} {r['category']}".lower()
            score = sum(1 for tok in tokens if tok in haystack)
            if score > best_score:
                best_score = score
                best_row = r
        return f"{best_row['title']}\n{best_row['content']}"

    async def guide_checklist_step(self, user_id: int, item_id: int, context: dict) -> dict:
        async with db.open_db() as conn:
            async with conn.execute(
                "SELECT id, title, content FROM knowledge_items WHERE id = ? AND is_active = 1",
                (item_id,),
            ) as cursor:
                row = await cursor.fetchone()
        if not row:
            return {"item_id": item_id, "hint": "Пункт чек-листа не найден.", "steps": []}
        lines = [line.strip() for line in row["content"].splitlines() if line.strip()]
        return {
            "item_id": row["id"],
            "title": row["title"],
            "hint": lines[0] if lines else row["content"],
            "steps": lines,
        }

    async def summarize_shift_coaching(self, user_id: int, recent_events: list[DomainEvent]) -> str:
        if not recent_events:
            return "Новых событий по смене нет. Проверьте чек-лист открытия точки."
        types = ", ".join(e.event_type for e in recent_events[:5])
        return f"Зафиксированы события ({len(recent_events)}): {types}."
