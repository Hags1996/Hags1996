"""Контракт и синхронизация для будущего подключения официального API iiko (деньги и время).

Настройки читаются только из переменных окружения (.env), без секретов в коде:
- IIKO_API_MODE: 'server' (iikoServer/OLAP) или 'cloud' (iikoCloud)
- IIKO_BASE_URL: адрес сервера/API
- IIKO_API_KEY: ключ доступа (или токен)
- IIKO_ORG_ID: идентификатор организации (для iikoCloud)
"""
from dataclasses import dataclass, field
from datetime import date
import logging
import os
import time
from typing import Protocol, runtime_checkable

import db
from core import ValidationDomainError
from core.hr import compute_accrued_pay, get_effective_rate_for_user

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class IikoConfig:
    mode: str = ""
    base_url: str = ""
    api_key: str = ""
    organization_id: str = ""

    @property
    def is_configured(self) -> bool:
        return bool(self.mode in ("server", "cloud") and self.base_url and self.api_key)


def load_iiko_config() -> IikoConfig:
    return IikoConfig(
        mode=os.getenv("IIKO_API_MODE", "").strip().lower(),
        base_url=os.getenv("IIKO_BASE_URL", "").strip().rstrip("/"),
        api_key=os.getenv("IIKO_API_KEY", "").strip(),
        organization_id=os.getenv("IIKO_ORG_ID", "").strip(),
    )


@dataclass(frozen=True, slots=True)
class IikoRevenueRecord:
    """Выручка точки из iiko за дату (и опционально часовой слот 0..23)."""
    branch_key: str
    date_str: str
    revenue_amount: int
    hour_slot: int | None = None


@dataclass(frozen=True, slots=True)
class IikoWorkShiftRecord:
    """Отработанное время сотрудника из iiko (для расчёта часов и начислений)."""
    user_key: str | int
    branch_key: str
    date_str: str
    worked_minutes: int
    late_minutes: int = 0


@dataclass(slots=True)
class IikoSyncResult:
    processed: int = 0
    skipped: int = 0
    errors: list[str] = field(default_factory=list)


@runtime_checkable
class IikoClientPort(Protocol):
    """Порт будущего адаптера iikoServer / iikoCloud."""

    async def fetch_revenue(self, branch_key: str, date_from: str, date_to: str) -> list[IikoRevenueRecord]:
        ...

    async def fetch_work_shifts(self, branch_key: str, date_from: str, date_to: str) -> list[IikoWorkShiftRecord]:
        ...


class UnconfiguredIikoClient:
    """Безопасная заглушка по умолчанию, пока доступ к iiko не настроен в .env."""

    async def fetch_revenue(self, branch_key: str, date_from: str, date_to: str) -> list[IikoRevenueRecord]:
        raise ValidationDomainError("Интеграция с iiko пока не настроена (задайте IIKO_* в .env).")

    async def fetch_work_shifts(self, branch_key: str, date_from: str, date_to: str) -> list[IikoWorkShiftRecord]:
        raise ValidationDomainError("Интеграция с iiko пока не настроена (задайте IIKO_* в .env).")


async def _find_branch_id(conn, branch_key: str) -> int | None:
    key = (branch_key or "").strip()
    if not key:
        return None
    async with conn.execute("PRAGMA table_info(branches)") as cur:
        cols = {row[1] for row in await cur.fetchall()}
    if "branch_code" in cols:
        sql = (
            "SELECT id FROM branches WHERE is_active = 1 "
            "AND (UPPER(branch_code) = UPPER(?) OR LOWER(code) = LOWER(?) OR name = ?) LIMIT 1"
        )
        params = (key, key, key)
    else:
        sql = (
            "SELECT id FROM branches WHERE is_active = 1 "
            "AND (LOWER(code) = LOWER(?) OR name = ?) LIMIT 1"
        )
        params = (key, key)
    async with conn.execute(sql, params) as cur:
        row = await cur.fetchone()
    return row["id"] if row else None


async def _find_user_id(conn, user_key: str | int) -> int | None:
    if isinstance(user_key, int):
        async with conn.execute("SELECT telegram_id FROM users WHERE telegram_id = ?", (user_key,)) as cur:
            row = await cur.fetchone()
        return row["telegram_id"] if row else None
    key = (user_key or "").strip()
    if not key:
        return None
    if key.isdigit():
        async with conn.execute("SELECT telegram_id FROM users WHERE telegram_id = ?", (int(key),)) as cur:
            row = await cur.fetchone()
        if row:
            return row["telegram_id"]
    async with conn.execute("PRAGMA table_info(users)") as cur:
        cols = {row[1] for row in await cur.fetchall()}
    if "employee_code" in cols:
        async with conn.execute(
            "SELECT telegram_id FROM users WHERE UPPER(employee_code) = UPPER(?) LIMIT 1",
            (key,),
        ) as cur:
            row = await cur.fetchone()
        if row:
            return row["telegram_id"]
    return None


def _valid_iso_date(date_str: str) -> bool:
    try:
        date.fromisoformat(date_str)
        return True
    except (ValueError, TypeError):
        return False


async def sync_iiko_revenue(
    records: list[IikoRevenueRecord],
    now_ts: int | None = None,
) -> IikoSyncResult:
    """Сохранить выгрузку выручки из iiko в branch_revenue_logs.

    Ошибка в одной записи не останавливает обработку остальных.
    """
    result = IikoSyncResult()
    if not records:
        return result
    now = int(time.time()) if now_ts is None else int(now_ts)
    async with db.open_db() as conn:
        for rec in records:
            if not _valid_iso_date(rec.date_str) or rec.revenue_amount < 0:
                result.skipped += 1
                result.errors.append(f"Некорректная запись выручки: {rec.branch_key}/{rec.date_str}")
                continue
            if rec.hour_slot is not None and not (0 <= rec.hour_slot <= 23):
                result.skipped += 1
                result.errors.append(f"Некорректный час: {rec.hour_slot}")
                continue
            branch_id = await _find_branch_id(conn, rec.branch_key)
            if branch_id is None:
                result.skipped += 1
                result.errors.append(f"Филиал не найден: {rec.branch_key}")
                continue
            await conn.execute(
                "INSERT INTO branch_revenue_logs (branch_id, date_str, hour_slot, revenue_amount, recorded_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (branch_id, rec.date_str, rec.hour_slot, int(rec.revenue_amount), now),
            )
            result.processed += 1
        await conn.commit()
    return result


async def sync_iiko_work_shifts(
    records: list[IikoWorkShiftRecord],
    now_ts: int | None = None,
) -> IikoSyncResult:
    """Сохранить отработанные смены из iiko в timesheets с расчётом начислений по ставке.

    Не перезаписывает строки, уже утверждённые/исправленные HR (verified/adjusted).
    Ошибка в одной записи не роняет остальные.
    """
    result = IikoSyncResult()
    if not records:
        return result
    now = int(time.time()) if now_ts is None else int(now_ts)
    async with db.open_db() as conn:
        for rec in records:
            if not _valid_iso_date(rec.date_str) or rec.worked_minutes < 0 or rec.late_minutes < 0:
                result.skipped += 1
                result.errors.append(f"Некорректная смена iiko: {rec.user_key}/{rec.date_str}")
                continue
            branch_id = await _find_branch_id(conn, rec.branch_key)
            user_id = await _find_user_id(conn, rec.user_key)
            if branch_id is None or user_id is None:
                result.skipped += 1
                result.errors.append(f"Не найден филиал/сотрудник: {rec.branch_key}/{rec.user_key}")
                continue

            async with conn.execute(
                "SELECT id, status FROM timesheets WHERE user_id = ? AND date_str = ?",
                (user_id, rec.date_str),
            ) as cur:
                existing = await cur.fetchone()
            if existing and existing["status"] in ("verified", "adjusted"):
                result.skipped += 1
                continue

            rate = await get_effective_rate_for_user(conn, user_id, rec.date_str)
            accrued = compute_accrued_pay(rate["salary_type"], rate["base_rate"], int(rec.worked_minutes)) if rate else 0

            if existing:
                await conn.execute(
                    "UPDATE timesheets SET branch_id = ?, actual_minutes = ?, late_minutes = ?, "
                    "accrued_pay = ?, updated_at = ? WHERE id = ?",
                    (branch_id, int(rec.worked_minutes), int(rec.late_minutes), accrued, now, existing["id"]),
                )
            else:
                await conn.execute(
                    "INSERT INTO timesheets "
                    "(user_id, branch_id, date_str, planned_minutes, actual_minutes, late_minutes, "
                    "accrued_pay, status, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, 'auto', ?)",
                    (user_id, branch_id, rec.date_str, int(rec.worked_minutes), int(rec.worked_minutes),
                     int(rec.late_minutes), accrued, now),
                )
            result.processed += 1
        await conn.commit()
    return result
