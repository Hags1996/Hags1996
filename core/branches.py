"""Отказоустойчивая работа со списком филиалов для бота.

Основной источник — таблица branches в базе данных. Старый статический список
остаётся только запасным вариантом (fallback), чтобы сбой БД или неизвестный
филиал не останавливали работу остальных функций бота.
"""
import logging

import db

logger = logging.getLogger(__name__)


async def get_branch_names(
    fallback_branches: list[str],
    default_branches: tuple[str, ...],
) -> list[str]:
    """Активные названия филиалов: из БД, с безопасным откатом на fallback при ошибке."""
    overridden = tuple(fallback_branches) != default_branches
    try:
        rows = await db.list_branches(active_only=True)
        db_names = [r["name"] for r in rows if r["name"]]
    except Exception as exc:
        logger.warning("branches: сбой чтения из БД, используется запасной список (%s)", type(exc).__name__)
        return list(fallback_branches)

    if overridden:
        # Сохраняем явно переопределённый список (например, в тестах) + динамически добавленные филиалы.
        extra = [n for n in db_names if n not in default_branches and n not in fallback_branches]
        return list(fallback_branches) + extra

    return db_names if db_names else list(fallback_branches)


async def is_known_branch(
    branch: str,
    fallback_branches: list[str],
    default_branches: tuple[str, ...],
) -> bool:
    if not branch or branch == db.NO_BRANCH:
        return False
    names = await get_branch_names(fallback_branches, default_branches)
    return branch in names


async def resolve_branch_name_by_code(
    branch_code: str,
    fallback_codes: dict[str, str],
) -> str | None:
    """Найти активный филиал по его коду (code / branch_code в БД, с откатом на fallback_codes)."""
    clean = (branch_code or "").strip()
    if not clean:
        return None
    try:
        dyn = await db.get_branch_by_code(clean)
        if dyn and dyn["is_active"]:
            return dyn["name"]
        if hasattr(db, "get_branch_by_branch_code"):
            dyn_short = await db.get_branch_by_branch_code(clean)
            if dyn_short and dyn_short["is_active"]:
                return dyn_short["name"]
    except Exception as exc:
        logger.warning("branches: ошибка поиска филиала по коду (%s)", type(exc).__name__)
    return {c: b for b, c in fallback_codes.items()}.get(clean)


async def resolve_branch_code_by_name(
    branch: str,
    fallback_codes: dict[str, str],
) -> str | None:
    """Найти код активного филиала по названию: сначала БД, затем fallback_codes."""
    if not branch or branch == db.NO_BRANCH:
        return None
    try:
        dyn = await db.get_branch_by_name(branch)
        if dyn and dyn["is_active"]:
            return dyn["code"]
    except Exception as exc:
        logger.warning("branches: ошибка получения кода филиала (%s)", type(exc).__name__)
    return fallback_codes.get(branch)
