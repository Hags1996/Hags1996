"""Корпоративный портал: онбординг, информация о сети/филиале, процессы, меню, вакансии, чек-листы."""
import time

import db
from core import NotFoundError, PermissionDeniedError, ValidationDomainError
from core.ai_hooks import DomainEvent, event_bus
from core.permissions import ADMIN_ROLES, Permission, require_permission

KNOWLEDGE_CATEGORIES = (
    "about_app",
    "branch_info",
    "chain_history",
    "menu",
    "processes",
    "vacancies",
    "checklist",
)

DEFAULT_KNOWLEDGE_SEED: tuple[tuple[str, str, str, int], ...] = (
    (
        "about_app",
        "О приложении",
        "Здесь видны ваши смены, кто сейчас на точке, личный план продаж, бонус и чек-листы дня.",
        1,
    ),
    (
        "chain_history",
        "История сети",
        "Мы строим сервис с честным продуктом, сильной командой и прозрачной системой мотивации.",
        2,
    ),
    (
        "processes",
        "Главные рабочие процессы",
        "Приход на смену за 10 минут до старта, QR-отметка у входа, прохождение чек-листа открытия.",
        3,
    ),
    (
        "menu",
        "Меню и стандарты подачи",
        "Актуальные техкарты напитков и десертов уточняйте у менеджера смены перед запуском.",
        4,
    ),
    (
        "vacancies",
        "Вакансии и рост",
        "Открыты позиции бариста, старшего смены и менеджера филиала. Рекомендуйте друзей управляющему.",
        5,
    ),
    (
        "checklist",
        "Открытие смены и кассы",
        "1. Проверить чистоту зала и оборудования.\n2. Сверить остатки и открыть кассовую смену.",
        6,
    ),
)


async def seed_default_knowledge():
    """Заполняет базовый онбординг, если таблица knowledge_items пуста."""
    async with db.open_db() as conn:
        async with conn.execute("SELECT 1 FROM knowledge_items LIMIT 1") as cur:
            if await cur.fetchone() is not None:
                return
        for cat, title, content, order_idx in DEFAULT_KNOWLEDGE_SEED:
            await conn.execute(
                "INSERT INTO knowledge_items (category, branch_id, title, content, order_index, is_active) "
                "VALUES (?, NULL, ?, ?, ?, 1)",
                (cat, title, content, order_idx),
            )
        await conn.commit()


async def list_knowledge(category: str | None = None, branch_id: int | None = None) -> list[dict]:
    if category is not None and category not in KNOWLEDGE_CATEGORIES:
        raise ValidationDomainError("Неизвестная категория базы знаний.")
    async with db.open_db() as conn:
        async with conn.execute(
            """
            SELECT id, category, branch_id, title, content, order_index
            FROM knowledge_items
            WHERE is_active = 1
              AND (? IS NULL OR category = ?)
              AND (branch_id IS NULL OR ? IS NULL OR branch_id = ?)
            ORDER BY order_index, id
            """,
            (category, category, branch_id, branch_id),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def create_knowledge_item(
    actor,
    category: str,
    title: str,
    content: str,
    branch_id: int | None = None,
    order_index: int = 0,
) -> dict:
    if category not in KNOWLEDGE_CATEGORIES:
        raise ValidationDomainError("Неизвестная категория базы знаний.")
    clean_title = (title or "").strip()
    clean_content = (content or "").strip()
    if not clean_title or len(clean_title) > 120:
        raise ValidationDomainError("Заголовок от 1 до 120 символов.")
    if not clean_content or len(clean_content) > 4000:
        raise ValidationDomainError("Содержимое от 1 до 4000 символов.")

    if branch_id is None and actor["role"] not in ADMIN_ROLES and actor["role"] != db.ROLE_HR:
        raise PermissionDeniedError("Общесетевые материалы создают кадровик, владелец или администратор.")
    require_permission(actor, Permission.MANAGE_BRANCH_KNOWLEDGE, target_branch_id=branch_id)

    async with db.open_db() as conn:
        cursor = await conn.execute(
            "INSERT INTO knowledge_items (category, branch_id, title, content, order_index, is_active) "
            "VALUES (?, ?, ?, ?, ?, 1)",
            (category, branch_id, clean_title, clean_content, int(order_index)),
        )
        item_id = cursor.lastrowid
        await conn.commit()
        async with conn.execute("SELECT * FROM knowledge_items WHERE id = ?", (item_id,)) as cur:
            return dict(await cur.fetchone())


async def complete_checklist_item(
    actor,
    item_id: int,
    date_str: str,
    notes: str = "",
    now_ts: int | None = None,
) -> dict:
    require_permission(actor, Permission.COMPLETE_CHECKLIST)
    async with db.open_db() as conn:
        async with conn.execute(
            "SELECT * FROM knowledge_items WHERE id = ? AND category = 'checklist' AND is_active = 1",
            (item_id,),
        ) as cur:
            item = await cur.fetchone()
        if not item:
            raise NotFoundError("Пункт чек-листа не найден.")
        if item["branch_id"] is not None and actor["branch_id"] != item["branch_id"]:
            raise PermissionDeniedError("Пункт чек-листа принадлежит другому филиалу.")
        now = int(time.time()) if now_ts is None else int(now_ts)
        await conn.execute(
            "INSERT OR IGNORE INTO checklist_completions (item_id, user_id, date_str, completed_at, notes) "
            "VALUES (?, ?, ?, ?, ?)",
            (item_id, actor["telegram_id"], date_str, now, (notes or "").strip()[:300]),
        )
        await conn.commit()
        async with conn.execute(
            "SELECT * FROM checklist_completions WHERE item_id = ? AND user_id = ? AND date_str = ?",
            (item_id, actor["telegram_id"], date_str),
        ) as cur:
            row = dict(await cur.fetchone())

    await event_bus.publish(
        DomainEvent(
            event_type="ChecklistCompleted",
            actor_id=actor["telegram_id"],
            branch_id=actor["branch_id"],
            payload={"item_id": item_id, "date_str": date_str},
            created_at=now,
        )
    )
    return row


async def get_checklist_with_status(actor, branch_id: int | None, date_str: str) -> list[dict]:
    require_permission(actor, Permission.COMPLETE_CHECKLIST)
    async with db.open_db() as conn:
        async with conn.execute(
            """
            SELECT k.id, k.title, k.content, k.order_index,
                   cc.completed_at, cc.notes
            FROM knowledge_items k
            LEFT JOIN checklist_completions cc
                ON cc.item_id = k.id AND cc.user_id = ? AND cc.date_str = ?
            WHERE k.category = 'checklist' AND k.is_active = 1
              AND (k.branch_id IS NULL OR k.branch_id = ?)
            ORDER BY k.order_index, k.id
            """,
            (actor["telegram_id"], date_str, branch_id),
        ) as cur:
            return [
                {
                    "id": r["id"],
                    "title": r["title"],
                    "content": r["content"],
                    "order_index": r["order_index"],
                    "completed": r["completed_at"] is not None,
                    "completed_at": r["completed_at"],
                    "notes": r["notes"] or "",
                }
                for r in await cur.fetchall()
            ]
