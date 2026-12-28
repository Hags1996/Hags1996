"""Штатное расписание (ставки/бонусные формулы) и автотабель."""
import time

import db
import shifts
from core import ConflictError, NotFoundError, PermissionDeniedError, ValidationDomainError
from core.permissions import Permission, can_access_branch, has_permission, require_permission
from core.schedules import checkin_note, shift_interval_minutes, shift_start_minute

VALID_SALARY_TYPES = frozenset({"hourly", "per_shift", "fixed_plus_bonus"})
VALID_TIMESHEET_STATUSES = frozenset({"auto", "verified", "adjusted"})
WAITER_POSITION_KEYWORDS = ("официант", "даяршы", "waiter")


def is_waiter_position(position: str | None) -> bool:
    """Возвращает True, если должность относится к официантам (бонусы отключены)."""
    low = (position or "").strip().lower()
    return any(kw in low for kw in WAITER_POSITION_KEYWORDS)


def compute_shift_duration_minutes(shift_time: str | None) -> int:
    iv = shift_interval_minutes(shift_time)
    if not iv:
        return 0
    return max(0, iv[1] - iv[0])


def compute_accrued_pay(
    salary_type: str,
    base_rate: int,
    actual_minutes: int,
    worked_shifts_in_month: int = 22,
) -> int:
    """Целочисленный расчёт начисленной базы (без бонусов продаж)."""
    if actual_minutes <= 0 or base_rate <= 0:
        return 0
    if salary_type == "hourly":
        return (actual_minutes * base_rate + 30) // 60
    if salary_type == "per_shift":
        return base_rate
    if salary_type == "fixed_plus_bonus":
        denom = max(1, worked_shifts_in_month)
        return base_rate // denom
    return 0


async def set_staffing_rate(
    actor,
    user_id: int,
    salary_type: str,
    base_rate: int,
    bonus_percent_bp: int,
    effective_from: str,
    now_ts: int | None = None,
) -> dict:
    require_permission(actor, Permission.EDIT_STAFFING_RATES)
    if salary_type not in VALID_SALARY_TYPES:
        raise ValidationDomainError("Неверный тип оплаты.")
    if base_rate < 0:
        raise ValidationDomainError("Базовая ставка не может быть отрицательной.")
    if not (0 <= bonus_percent_bp <= 10000):
        raise ValidationDomainError("Процент бонуса должен быть в диапазоне 0..10000 б.п.")
    target = await db.get_user(user_id)
    if not target:
        raise NotFoundError("Сотрудник не найден.")
    if is_waiter_position(target["position"]):
        if salary_type == "fixed_plus_bonus" or int(bonus_percent_bp) > 0:
            raise ValidationDomainError("Для официантов бонусы отключены.")
        bonus_percent_bp = 0

    now = int(time.time()) if now_ts is None else int(now_ts)
    async with db.open_db() as conn:
        cursor = await conn.execute(
            "INSERT INTO staffing_rates "
            "(user_id, salary_type, base_rate, bonus_percent_bp, effective_from, updated_by, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (user_id, salary_type, int(base_rate), int(bonus_percent_bp), effective_from, actor["telegram_id"], now),
        )
        rate_id = cursor.lastrowid
        await conn.commit()
    return {
        "id": rate_id,
        "user_id": user_id,
        "salary_type": salary_type,
        "base_rate": int(base_rate),
        "bonus_percent_bp": int(bonus_percent_bp),
        "effective_from": effective_from,
        "updated_at": now,
    }


async def get_staffing_rates(actor, branch_id: int | None = None, user_id: int | None = None) -> list[dict]:
    if user_id is not None and int(actor["telegram_id"]) == int(user_id):
        require_permission(actor, Permission.VIEW_OWN_PAY)
    else:
        require_permission(actor, Permission.VIEW_STAFFING_RATES)

    async with db.open_db() as conn:
        async with conn.execute(
            """
            SELECT sr.*, u.full_name, u.position, u.branch, u.branch_id
            FROM staffing_rates sr
            JOIN users u ON u.telegram_id = sr.user_id
            WHERE sr.id IN (
                SELECT MAX(id) FROM staffing_rates GROUP BY user_id
            )
            AND (? IS NULL OR u.branch_id = ?)
            AND (? IS NULL OR sr.user_id = ?)
            ORDER BY u.full_name
            """,
            (branch_id, branch_id, user_id, user_id),
        ) as cur:
            rows = [dict(r) for r in await cur.fetchall()]
    for r in rows:
        if is_waiter_position(r.get("position")):
            r["bonus_percent_bp"] = 0
    return rows


async def get_effective_rate_for_user(conn, user_id: int, on_date: str):
    async with conn.execute(
        "SELECT salary_type, base_rate, bonus_percent_bp FROM staffing_rates "
        "WHERE user_id = ? AND effective_from <= ? ORDER BY effective_from DESC, id DESC LIMIT 1",
        (user_id, on_date),
    ) as cur:
        return await cur.fetchone()


async def generate_timesheets(
    actor,
    branch_id: int,
    date_from: str,
    date_to: str,
    overwrite_auto: bool = True,
    now_ts: int | None = None,
) -> list[dict]:
    """Сформировать автотабель по филиалу за период из смен, QR-отметок и ставок."""
    if has_permission(actor, Permission.VIEW_ALL_TIMESHEETS):
        require_permission(actor, Permission.VIEW_ALL_TIMESHEETS)
    else:
        require_permission(actor, Permission.VIEW_BRANCH_TIMESHEET, target_branch_id=branch_id)
    branch = await db.get_branch(branch_id)
    if not branch:
        raise NotFoundError("Филиал не найден.")

    now = int(time.time()) if now_ts is None else int(now_ts)

    async with db.open_db() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        try:
            async with conn.execute(
                """
                SELECT
                    u.telegram_id AS user_id,
                    s.date_str AS date_str,
                    s.shift_time AS shift_time,
                    a.ts AS arrived_ts
                FROM users u
                JOIN schedules s ON s.user_id = u.telegram_id
                    AND s.date_str >= ? AND s.date_str <= ?
                LEFT JOIN attendance a ON a.user_id = u.telegram_id AND a.date_str = s.date_str
                WHERE (u.branch_id = ? OR u.branch = ?) AND u.status = ?
                ORDER BY s.date_str, u.telegram_id
                """,
                (date_from, date_to, branch_id, branch["name"], db.USER_ACTIVE),
            ) as cur:
                sched_rows = await cur.fetchall()

            async with conn.execute(
                "SELECT sr.user_id, sr.salary_type, sr.base_rate, sr.effective_from "
                "FROM staffing_rates sr "
                "JOIN users u ON u.telegram_id = sr.user_id "
                "WHERE u.branch_id = ? OR u.branch = ? "
                "ORDER BY sr.user_id, sr.effective_from DESC, sr.id DESC",
                (branch_id, branch["name"]),
            ) as rcur:
                rates_by_user: dict[int, list] = {}
                for rr in await rcur.fetchall():
                    rates_by_user.setdefault(rr["user_id"], []).append(rr)

            shift_counts_by_user: dict[int, int] = {}
            for r in sched_rows:
                if shifts.parse_shift(r["shift_time"]) not in (None, shifts.DAY_OFF):
                    shift_counts_by_user[r["user_id"]] = shift_counts_by_user.get(r["user_id"], 0) + 1

            async with conn.execute(
                "SELECT user_id, date_str, status FROM timesheets WHERE branch_id = ? AND date_str >= ? AND date_str <= ?",
                (branch_id, date_from, date_to),
            ) as tcur:
                existing_statuses = {(tr["user_id"], tr["date_str"]): tr["status"] for tr in await tcur.fetchall()}

            for r in sched_rows:
                uid = r["user_id"]
                d_str = r["date_str"]
                cur_status = existing_statuses.get((uid, d_str))
                if cur_status in ("verified", "adjusted"):
                    continue
                if cur_status == "auto" and not overwrite_auto:
                    continue

                planned = compute_shift_duration_minutes(r["shift_time"])
                arr_ts = r["arrived_ts"]
                late = 0
                actual = 0
                if arr_ts is not None and planned > 0:
                    from datetime import datetime

                    arr_dt = datetime.fromtimestamp(arr_ts)
                    start = shift_start_minute(r["shift_time"])
                    if start is not None:
                        late = max(0, arr_dt.hour * 60 + arr_dt.minute - start)
                    actual = max(0, planned - late)

                rate = next((rt for rt in rates_by_user.get(uid, ()) if rt["effective_from"] <= d_str), None)
                pay = 0
                if rate:
                    pay = compute_accrued_pay(
                        rate["salary_type"],
                        rate["base_rate"],
                        actual,
                        shift_counts_by_user.get(uid, 22),
                    )

                await conn.execute(
                    """
                    INSERT INTO timesheets
                        (user_id, branch_id, date_str, planned_minutes, actual_minutes, late_minutes, status, accrued_pay, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, 'auto', ?, ?)
                    ON CONFLICT(user_id, date_str) DO UPDATE SET
                        branch_id = excluded.branch_id,
                        planned_minutes = excluded.planned_minutes,
                        actual_minutes = excluded.actual_minutes,
                        late_minutes = excluded.late_minutes,
                        accrued_pay = excluded.accrued_pay,
                        updated_at = excluded.updated_at
                    WHERE timesheets.status = 'auto'
                    """,
                    (uid, branch_id, d_str, planned, actual, late, pay, now),
                )
            await conn.commit()
        except BaseException:
            await conn.rollback()
            raise

    return await list_timesheets(actor, branch_id=branch_id, date_from=date_from, date_to=date_to)


async def list_timesheets(
    actor,
    branch_id: int | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    limit: int = 200,
    offset: int = 0,
) -> list[dict]:
    if has_permission(actor, Permission.VIEW_ALL_TIMESHEETS):
        require_permission(actor, Permission.VIEW_ALL_TIMESHEETS)
    elif branch_id is not None:
        require_permission(actor, Permission.VIEW_BRANCH_TIMESHEET, target_branch_id=branch_id)
    else:
        branch_id = actor["branch_id"]
        require_permission(actor, Permission.VIEW_BRANCH_TIMESHEET, target_branch_id=branch_id)

    async with db.open_db() as conn:
        async with conn.execute(
            """
            SELECT t.*, u.full_name, u.position
            FROM timesheets t
            JOIN users u ON u.telegram_id = t.user_id
            WHERE (? IS NULL OR t.branch_id = ?)
              AND (? IS NULL OR t.date_str >= ?)
              AND (? IS NULL OR t.date_str <= ?)
            ORDER BY t.date_str DESC, u.full_name
            LIMIT ? OFFSET ?
            """,
            (branch_id, branch_id, date_from, date_from, date_to, date_to, limit, offset),
        ) as cur:
            rows = [dict(r) for r in await cur.fetchall()]
    for r in rows:
        if is_waiter_position(r.get("position")):
            r["bonus_percent_bp"] = 0
    return rows


async def adjust_or_verify_timesheet(
    actor,
    timesheet_id: int,
    status: str,
    actual_minutes: int | None = None,
    late_minutes: int | None = None,
    accrued_pay: int | None = None,
    now_ts: int | None = None,
) -> dict:
    if status not in VALID_TIMESHEET_STATUSES:
        raise ValidationDomainError("Недопустимый статус табеля.")
    if actual_minutes is not None and actual_minutes < 0:
        raise ValidationDomainError("Отработанные минуты не могут быть отрицательными.")
    if late_minutes is not None and late_minutes < 0:
        raise ValidationDomainError("Опоздание не может быть отрицательным.")
    if accrued_pay is not None and accrued_pay < 0:
        raise ValidationDomainError("Начисление не может быть отрицательным.")

    async with db.open_db() as conn:
        async with conn.execute("SELECT * FROM timesheets WHERE id = ?", (timesheet_id,)) as cur:
            row = await cur.fetchone()
        if not row:
            raise NotFoundError("Запись табеля не найдена.")

        if status == "verified":
            require_permission(actor, Permission.VERIFY_TIMESHEET)
        else:
            if has_permission(actor, Permission.VERIFY_TIMESHEET):
                pass
            else:
                require_permission(actor, Permission.ADJUST_BRANCH_TIMESHEET, target_branch_id=row["branch_id"])
                if not can_access_branch(actor, target_branch_id=row["branch_id"]):
                    raise PermissionDeniedError("Чужой филиал.")

        now = int(time.time()) if now_ts is None else int(now_ts)
        new_actual = int(actual_minutes) if actual_minutes is not None else row["actual_minutes"]
        new_late = int(late_minutes) if late_minutes is not None else row["late_minutes"]
        new_pay = int(accrued_pay) if accrued_pay is not None else row["accrued_pay"]
        verified_by = actor["telegram_id"] if status in ("verified", "adjusted") else None

        await conn.execute(
            "UPDATE timesheets SET actual_minutes = ?, late_minutes = ?, accrued_pay = ?, "
            "status = ?, verified_by = ?, updated_at = ? WHERE id = ?",
            (new_actual, new_late, new_pay, status, verified_by, now, timesheet_id),
        )
        await conn.commit()
        async with conn.execute("SELECT * FROM timesheets WHERE id = ?", (timesheet_id,)) as cur:
            return dict(await cur.fetchone())
