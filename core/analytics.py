"""Аналитика, медианы, планы продаж, бонусы, ФОТ, выработка на час и лидерборды."""
from datetime import date, datetime, timedelta
import statistics
import time

import db
import shifts
from core import NotFoundError, PermissionDeniedError, ValidationDomainError
from core.hr import compute_shift_duration_minutes
from core.permissions import (
    Permission,
    can_access_branch,
    has_permission,
    require_permission,
)
from core.schedules import shift_start_minute


def compute_median(values: list[int | float]) -> float:
    """Точная статистическая медиана (устойчива к выбросам, 0.0 для пустого списка)."""
    if not values:
        return 0.0
    return float(statistics.median(values))


def compute_sales_bonus(amount: int, bonus_percent_bp: int) -> int:
    """Целочисленный расчёт бонуса от продаж по ставке в базисных пунктах (100 б.п. = 1%)."""
    if amount <= 0 or bonus_percent_bp <= 0:
        return 0
    return (int(amount) * int(bonus_percent_bp) + 5000) // 10000


def _validate_month(period_month: str):
    if len(period_month) != 7 or period_month[4] != "-":
        raise ValidationDomainError("Формат месяца должен быть ГГГГ-ММ.")
    try:
        date.fromisoformat(f"{period_month}-01")
    except ValueError as exc:
        raise ValidationDomainError("Некорректный месяц.") from exc


async def set_sales_plan(
    actor,
    user_id: int,
    period_month: str,
    target_amount: int,
    actual_amount: int | None = None,
    now_ts: int | None = None,
) -> dict:
    _validate_month(period_month)
    if target_amount < 0:
        raise ValidationDomainError("Цель плана продаж не может быть отрицательной.")
    if actual_amount is not None and actual_amount < 0:
        raise ValidationDomainError("Факт продаж не может быть отрицательным.")

    target = await db.get_user(user_id)
    if not target or target["branch_id"] is None:
        raise NotFoundError("Сотрудник или его филиал не найдены.")

    is_self = int(actor["telegram_id"]) == int(user_id)
    can_update_actual = has_permission(actor, Permission.UPDATE_SALES_ACTUAL) and can_access_branch(
        actor, target_branch_id=target["branch_id"], target_branch_name=target["branch"]
    )
    if is_self:
        require_permission(actor, Permission.MANAGE_OWN_SALES_PLAN)
        if actual_amount is not None and not can_update_actual:
            raise PermissionDeniedError("Фактические продажи фиксирует руководитель.")
    else:
        if not can_update_actual:
            raise PermissionDeniedError("Недостаточно прав для изменения плана сотрудника.")

    now = int(time.time()) if now_ts is None else int(now_ts)
    async with db.open_db() as conn:
        async with conn.execute(
            "SELECT actual_amount FROM sales_plans WHERE user_id = ? AND period_month = ?",
            (user_id, period_month),
        ) as cur:
            existing = await cur.fetchone()
        new_actual = (
            int(actual_amount)
            if actual_amount is not None
            else (existing["actual_amount"] if existing else 0)
        )
        await conn.execute(
            """
            INSERT INTO sales_plans (user_id, branch_id, period_month, target_amount, actual_amount, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id, period_month) DO UPDATE SET
                branch_id = excluded.branch_id,
                target_amount = excluded.target_amount,
                actual_amount = excluded.actual_amount,
                updated_at = excluded.updated_at
            """,
            (user_id, target["branch_id"], period_month, int(target_amount), new_actual, now),
        )
        await conn.commit()
        async with conn.execute(
            "SELECT * FROM sales_plans WHERE user_id = ? AND period_month = ?",
            (user_id, period_month),
        ) as cur:
            return dict(await cur.fetchone())


async def update_sales_actual(
    actor,
    user_id: int,
    period_month: str,
    actual_amount: int,
    now_ts: int | None = None,
) -> dict:
    _validate_month(period_month)
    if actual_amount < 0:
        raise ValidationDomainError("Факт продаж не может быть отрицательным.")
    target = await db.get_user(user_id)
    if not target or target["branch_id"] is None:
        raise NotFoundError("Сотрудник не найден.")
    require_permission(
        actor,
        Permission.UPDATE_SALES_ACTUAL,
        target_branch_id=target["branch_id"],
        target_branch_name=target["branch"],
    )
    now = int(time.time()) if now_ts is None else int(now_ts)
    async with db.open_db() as conn:
        await conn.execute(
            """
            INSERT INTO sales_plans (user_id, branch_id, period_month, target_amount, actual_amount, updated_at)
            VALUES (?, ?, ?, 0, ?, ?)
            ON CONFLICT(user_id, period_month) DO UPDATE SET
                actual_amount = excluded.actual_amount,
                updated_at = excluded.updated_at
            """,
            (user_id, target["branch_id"], period_month, int(actual_amount), now),
        )
        await conn.commit()
        async with conn.execute(
            "SELECT * FROM sales_plans WHERE user_id = ? AND period_month = ?",
            (user_id, period_month),
        ) as cur:
            return dict(await cur.fetchone())


async def get_worker_compensation_overview(actor, user_id: int, period_month: str) -> dict:
    """Личный план продаж, ожидаемый и текущий бонус, начисленная ЗП и медианы."""
    _validate_month(period_month)
    target = await db.get_user(user_id)
    if not target:
        raise NotFoundError("Сотрудник не найден.")

    if int(actor["telegram_id"]) == int(user_id):
        require_permission(actor, Permission.VIEW_OWN_PAY)
    else:
        if has_permission(actor, Permission.VIEW_STAFFING_RATES) or has_permission(actor, Permission.VIEW_NETWORK_ANALYTICS):
            pass
        else:
            require_permission(
                actor,
                Permission.VIEW_TEAM_EFFICIENCY,
                target_branch_id=target["branch_id"],
                target_branch_name=target["branch"],
            )

    month_prefix = f"{period_month}-%"
    async with db.open_db() as conn:
        async with conn.execute(
            "SELECT salary_type, base_rate, bonus_percent_bp FROM staffing_rates "
            "WHERE user_id = ? ORDER BY effective_from DESC, id DESC LIMIT 1",
            (user_id,),
        ) as cur:
            rate_row = await cur.fetchone()

        async with conn.execute(
            "SELECT target_amount, actual_amount FROM sales_plans WHERE user_id = ? AND period_month = ?",
            (user_id, period_month),
        ) as cur:
            plan_row = await cur.fetchone()

        async with conn.execute(
            "SELECT COALESCE(SUM(accrued_pay), 0) AS pay, COALESCE(SUM(actual_minutes), 0) AS mins "
            "FROM timesheets WHERE user_id = ? AND date_str LIKE ?",
            (user_id, month_prefix),
        ) as cur:
            ts_row = await cur.fetchone()

        # Персональная история начислений по месяцам (табель + бонус продаж)
        async with conn.execute(
            """
            SELECT substr(date_str, 1, 7) AS m, COALESCE(SUM(accrued_pay), 0) AS pay
            FROM timesheets WHERE user_id = ?
            GROUP BY m
            """,
            (user_id,),
        ) as cur:
            personal_ts_months = {r["m"]: r["pay"] for r in await cur.fetchall()}

        async with conn.execute(
            "SELECT period_month, actual_amount FROM sales_plans WHERE user_id = ?",
            (user_id,),
        ) as cur:
            personal_sales_months = {r["period_month"]: r["actual_amount"] for r in await cur.fetchall()}

        bonus_bp = rate_row["bonus_percent_bp"] if rate_row else 0
        personal_months = set(personal_ts_months) | set(personal_sales_months)
        personal_monthly_totals = [
            personal_ts_months.get(m, 0) + compute_sales_bonus(personal_sales_months.get(m, 0), bonus_bp)
            for m in sorted(personal_months)
        ]

        # Медиана по филиалу за все месяцы с данными (или за текущий месяц, если данных 1 месяц)
        branch_monthly_totals: list[int] = []
        if target["branch_id"] is not None:
            async with conn.execute(
                """
                WITH active_staff AS (
                    SELECT telegram_id FROM users WHERE branch_id = ? AND status = ?
                ),
                latest_rates AS (
                    SELECT sr.user_id, sr.bonus_percent_bp
                    FROM staffing_rates sr
                    WHERE sr.id IN (SELECT MAX(id) FROM staffing_rates GROUP BY user_id)
                ),
                ts_m AS (
                    SELECT t.user_id, substr(t.date_str, 1, 7) AS m, SUM(t.accrued_pay) AS pay
                    FROM timesheets t
                    JOIN active_staff a ON a.telegram_id = t.user_id
                    GROUP BY t.user_id, m
                ),
                sp_m AS (
                    SELECT sp.user_id, sp.period_month AS m, sp.actual_amount
                    FROM sales_plans sp
                    JOIN active_staff a ON a.telegram_id = sp.user_id
                )
                SELECT
                    COALESCE(ts_m.pay, 0) AS pay,
                    COALESCE(sp_m.actual_amount, 0) AS sales,
                    COALESCE(lr.bonus_percent_bp, 0) AS bp
                FROM ts_m
                LEFT JOIN sp_m ON sp_m.user_id = ts_m.user_id AND sp_m.m = ts_m.m
                LEFT JOIN latest_rates lr ON lr.user_id = ts_m.user_id
                UNION ALL
                SELECT
                    0 AS pay,
                    sp_m.actual_amount AS sales,
                    COALESCE(lr.bonus_percent_bp, 0) AS bp
                FROM sp_m
                LEFT JOIN ts_m ON ts_m.user_id = sp_m.user_id AND ts_m.m = sp_m.m
                LEFT JOIN latest_rates lr ON lr.user_id = sp_m.user_id
                WHERE ts_m.user_id IS NULL
                """,
                (target["branch_id"], db.USER_ACTIVE),
            ) as cur:
                for r in await cur.fetchall():
                    branch_monthly_totals.append(r["pay"] + compute_sales_bonus(r["sales"], r["bp"]))

    target_amount = plan_row["target_amount"] if plan_row else 0
    actual_amount = plan_row["actual_amount"] if plan_row else 0
    expected_bonus = compute_sales_bonus(target_amount, bonus_bp)
    current_bonus = compute_sales_bonus(actual_amount, bonus_bp)
    accrued_base = ts_row["pay"] if ts_row else 0
    worked_minutes = ts_row["mins"] if ts_row else 0
    progress_pct = round((actual_amount / target_amount) * 100.0, 1) if target_amount > 0 else 0.0

    return {
        "user_id": user_id,
        "period_month": period_month,
        "salary_type": rate_row["salary_type"] if rate_row else None,
        "base_rate": rate_row["base_rate"] if rate_row else 0,
        "bonus_percent_bp": bonus_bp,
        "target_amount": target_amount,
        "actual_amount": actual_amount,
        "progress_percent": progress_pct,
        "expected_bonus": expected_bonus,
        "current_bonus": current_bonus,
        "accrued_base_pay": accrued_base,
        "current_total_pay": accrued_base + current_bonus,
        "worked_hours": round(worked_minutes / 60.0, 2),
        "personal_monthly_median_pay": compute_median(personal_monthly_totals),
        "branch_monthly_median_pay": compute_median(branch_monthly_totals),
    }


async def calculate_weekly_leaderboard(
    actor,
    branch_id: int,
    week_start: str,
    top1_bonus_amount: int = 15_000,
    persist: bool = True,
) -> dict:
    """Лидерборд эффективности недели по филиалу, медиана и Топ-1 бонус."""
    require_permission(actor, Permission.VIEW_BRANCH_LEADERBOARD, target_branch_id=branch_id)
    try:
        start_dt = date.fromisoformat(week_start)
    except ValueError as exc:
        raise ValidationDomainError("Некорректная дата начала недели (ГГГГ-ММ-ДД).") from exc
    week_end = (start_dt + timedelta(days=6)).isoformat()
    period_month = week_start[:7]

    branch = await db.get_branch(branch_id)
    if not branch:
        raise NotFoundError("Филиал не найден.")

    async with db.open_db() as conn:
        async with conn.execute(
            """
            SELECT u.telegram_id, u.full_name, u.position, u.role
            FROM users u
            WHERE (u.branch_id = ? OR u.branch = ?) AND u.status = ?
            """,
            (branch_id, branch["name"], db.USER_ACTIVE),
        ) as cur:
            users = await cur.fetchall()

        async with conn.execute(
            "SELECT user_id, date_str, shift_time FROM schedules "
            "WHERE date_str >= ? AND date_str <= ?",
            (week_start, week_end),
        ) as cur:
            sched_by_user: dict[int, list] = {}
            for r in await cur.fetchall():
                sched_by_user.setdefault(r["user_id"], []).append(r)

        async with conn.execute(
            "SELECT user_id, date_str, ts, note FROM attendance "
            "WHERE branch = ? AND date_str >= ? AND date_str <= ?",
            (branch["name"], week_start, week_end),
        ) as cur:
            att_by_user: dict[int, list] = {}
            for r in await cur.fetchall():
                att_by_user.setdefault(r["user_id"], []).append(r)

        async with conn.execute(
            "SELECT user_id, target_amount, actual_amount FROM sales_plans "
            "WHERE branch_id = ? AND period_month = ?",
            (branch_id, period_month),
        ) as cur:
            plans_by_user = {r["user_id"]: r for r in await cur.fetchall()}

        async with conn.execute(
            "SELECT COUNT(*) FROM knowledge_items "
            "WHERE category = 'checklist' AND is_active = 1 AND (branch_id IS NULL OR branch_id = ?)",
            (branch_id,),
        ) as cur:
            checklist_total = (await cur.fetchone())[0] or 0

        async with conn.execute(
            "SELECT user_id, COUNT(*) AS cnt FROM checklist_completions "
            "WHERE date_str >= ? AND date_str <= ? GROUP BY user_id",
            (week_start, week_end),
        ) as cur:
            chk_by_user = {r["user_id"]: r["cnt"] for r in await cur.fetchall()}

        entries = []
        for u in users:
            uid = u["telegram_id"]
            work_shifts = [
                s for s in sched_by_user.get(uid, ())
                if shifts.parse_shift(s["shift_time"]) not in (None, shifts.DAY_OFF)
            ]
            att_list = att_by_user.get(uid, ())
            on_time = 0
            late_total = 0
            shift_map = {s["date_str"]: s["shift_time"] for s in work_shifts}
            for a in att_list:
                st = shift_map.get(a["date_str"])
                start_m = shift_start_minute(st)
                if start_m is not None:
                    arr = datetime.fromtimestamp(a["ts"])
                    late_m = max(0, arr.hour * 60 + arr.minute - start_m)
                    late_total += late_m
                    if late_m == 0:
                        on_time += 1
                elif "опоздание" not in (a["note"] or ""):
                    on_time += 1

            planned_cnt = len(work_shifts)
            att_cnt = len(att_list)
            att_ratio = min(1.0, att_cnt / planned_cnt) if planned_cnt > 0 else (1.0 if att_cnt > 0 else 0.0)
            on_time_ratio = (on_time / att_cnt) if att_cnt > 0 else 0.0

            expected_chk = checklist_total * max(1, att_cnt) if (checklist_total > 0 and att_cnt > 0) else 0
            chk_ratio = min(1.0, chk_by_user.get(uid, 0) / expected_chk) if expected_chk > 0 else 0.0

            plan = plans_by_user.get(uid)
            sales_actual = plan["actual_amount"] if plan else 0
            sales_target = plan["target_amount"] if plan else 0
            sales_ratio = min(1.5, sales_actual / sales_target) if sales_target > 0 else (0.5 if sales_actual > 0 else 0.0)

            score = round(att_ratio * 30.0 + on_time_ratio * 25.0 + chk_ratio * 15.0 + sales_ratio * 30.0, 2)
            entries.append(
                {
                    "user_id": uid,
                    "full_name": u["full_name"],
                    "position": u["position"],
                    "role": u["role"],
                    "score": score,
                    "sales_actual": sales_actual,
                    "sales_target": sales_target,
                    "on_time_count": on_time,
                    "attended_count": att_cnt,
                    "late_minutes": late_total,
                    "is_top1_bonus": False,
                    "bonus_amount": 0,
                }
            )

        entries.sort(key=lambda e: (-e["score"], -e["sales_actual"], e["late_minutes"], e["user_id"]))
        for idx, item in enumerate(entries, start=1):
            item["rank"] = idx
            if idx == 1 and item["score"] > 0:
                item["is_top1_bonus"] = True
                item["bonus_amount"] = int(top1_bonus_amount)

        if persist and entries:
            await conn.execute("BEGIN IMMEDIATE")
            try:
                for item in entries:
                    await conn.execute(
                        """
                        INSERT INTO weekly_efficiency
                            (week_start, branch_id, user_id, score, rank, is_top1_bonus, bonus_amount)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(week_start, branch_id, user_id) DO UPDATE SET
                            score = excluded.score,
                            rank = excluded.rank,
                            is_top1_bonus = excluded.is_top1_bonus,
                            bonus_amount = excluded.bonus_amount
                        """,
                        (
                            week_start,
                            branch_id,
                            item["user_id"],
                            item["score"],
                            item["rank"],
                            1 if item["is_top1_bonus"] else 0,
                            item["bonus_amount"],
                        ),
                    )
                await conn.commit()
            except BaseException:
                await conn.rollback()
                raise

    return {
        "branch_id": branch_id,
        "branch_name": branch["name"],
        "week_start": week_start,
        "week_end": week_end,
        "median_score": compute_median([e["score"] for e in entries]),
        "median_sales": compute_median([e["sales_actual"] for e in entries]),
        "top_performer": entries[0] if entries and entries[0]["is_top1_bonus"] else None,
        "leaderboard": entries,
    }


async def get_manager_team_efficiency(actor, manager_id: int, period_month: str) -> dict:
    """Эффективность закреплённой команды менеджера + его ранг среди менеджеров и филиалов."""
    _validate_month(period_month)
    mgr = await db.get_user(manager_id)
    if not mgr:
        raise NotFoundError("Менеджер не найден.")

    if int(actor["telegram_id"]) == int(manager_id):
        require_permission(actor, Permission.VIEW_TEAM_EFFICIENCY)
    else:
        require_permission(
            actor,
            Permission.VIEW_NETWORK_ANALYTICS,
        )

    month_prefix = f"{period_month}-%"
    async with db.open_db() as conn:
        async with conn.execute(
            "SELECT worker_id FROM manager_team_links WHERE manager_id = ?",
            (manager_id,),
        ) as cur:
            linked_ids = [r[0] for r in await cur.fetchall()]

        if not linked_ids and mgr["branch_id"] is not None:
            async with conn.execute(
                "SELECT telegram_id FROM users WHERE branch_id = ? AND role = ? AND status = ?",
                (mgr["branch_id"], db.ROLE_WORKER, db.USER_ACTIVE),
            ) as cur:
                linked_ids = [r[0] for r in await cur.fetchall()]

        team_members = []
        if linked_ids:
            placeholders = ",".join("?" for _ in linked_ids)
            async with conn.execute(
                f"""
                SELECT
                    u.telegram_id AS user_id,
                    u.full_name,
                    u.position,
                    COALESCE((SELECT SUM(t.actual_minutes) FROM timesheets t WHERE t.user_id = u.telegram_id AND t.date_str LIKE ?), 0) AS actual_minutes,
                    COALESCE((SELECT SUM(t.late_minutes) FROM timesheets t WHERE t.user_id = u.telegram_id AND t.date_str LIKE ?), 0) AS late_minutes,
                    COALESCE((SELECT sp.target_amount FROM sales_plans sp WHERE sp.user_id = u.telegram_id AND sp.period_month = ?), 0) AS target_amount,
                    COALESCE((SELECT sp.actual_amount FROM sales_plans sp WHERE sp.user_id = u.telegram_id AND sp.period_month = ?), 0) AS actual_amount
                FROM users u
                WHERE u.telegram_id IN ({placeholders}) AND u.status = ?
                ORDER BY u.full_name
                """,
                (month_prefix, month_prefix, period_month, period_month, *linked_ids, db.USER_ACTIVE),
            ) as cur:
                for r in await cur.fetchall():
                    target = r["target_amount"]
                    actual = r["actual_amount"]
                    pct = round((actual / target) * 100.0, 1) if target > 0 else 0.0
                    team_members.append(
                        {
                            "user_id": r["user_id"],
                            "full_name": r["full_name"],
                            "position": r["position"],
                            "worked_hours": round(r["actual_minutes"] / 60.0, 2),
                            "late_minutes": r["late_minutes"],
                            "target_amount": target,
                            "actual_amount": actual,
                            "plan_completion_percent": pct,
                        }
                    )

        # Рейтинг среди всех менеджеров/управляющих и рейтинг филиалов
        async with conn.execute(
            """
            SELECT u.telegram_id, u.full_name, u.branch_id,
                   COALESCE((SELECT sp.actual_amount FROM sales_plans sp WHERE sp.user_id = u.telegram_id AND sp.period_month = ?), 0) AS own_sales,
                   COALESCE((SELECT SUM(sp2.actual_amount) FROM sales_plans sp2 WHERE sp2.branch_id = u.branch_id AND sp2.period_month = ?), 0) AS branch_sales
            FROM users u
            WHERE u.role IN (?, ?) AND u.status = ?
            ORDER BY branch_sales DESC, own_sales DESC, u.telegram_id
            """,
            (period_month, period_month, db.ROLE_MANAGER, db.ROLE_BRANCH_ADMIN, db.USER_ACTIVE),
        ) as cur:
            mgr_rows = await cur.fetchall()

        async with conn.execute(
            """
            SELECT b.id AS branch_id, b.name,
                   COALESCE(SUM(sp.actual_amount), 0) AS total_sales
            FROM branches b
            LEFT JOIN sales_plans sp ON sp.branch_id = b.id AND sp.period_month = ?
            WHERE b.is_active = 1
            GROUP BY b.id
            ORDER BY total_sales DESC, b.id
            """,
            (period_month,),
        ) as cur:
            branch_rows = await cur.fetchall()

    mgr_rank = next((i + 1 for i, r in enumerate(mgr_rows) if r["telegram_id"] == manager_id), None)
    branch_rank = next((i + 1 for i, r in enumerate(branch_rows) if r["branch_id"] == mgr["branch_id"]), None)

    return {
        "manager_id": manager_id,
        "branch_id": mgr["branch_id"],
        "period_month": period_month,
        "manager_rank": mgr_rank,
        "total_managers": len(mgr_rows),
        "branch_rank": branch_rank,
        "total_branches": len(branch_rows),
        "team_size": len(team_members),
        "team_median_sales": compute_median([m["actual_amount"] for m in team_members]),
        "team_members": team_members,
    }


async def record_branch_revenue(
    actor,
    branch_id: int,
    date_str: str,
    revenue_amount: int,
    hour_slot: int | None = None,
    now_ts: int | None = None,
) -> dict:
    require_permission(actor, Permission.RECORD_BRANCH_REVENUE, target_branch_id=branch_id)
    try:
        date.fromisoformat(date_str)
    except ValueError as exc:
        raise ValidationDomainError("Некорректная дата.") from exc
    if revenue_amount < 0:
        raise ValidationDomainError("Выручка не может быть отрицательной.")
    if hour_slot is not None and not (0 <= hour_slot <= 23):
        raise ValidationDomainError("Час должен быть в диапазоне 0..23.")
    branch = await db.get_branch(branch_id)
    if not branch:
        raise NotFoundError("Филиал не найден.")

    now = int(time.time()) if now_ts is None else int(now_ts)
    async with db.open_db() as conn:
        cursor = await conn.execute(
            "INSERT INTO branch_revenue_logs (branch_id, date_str, hour_slot, revenue_amount, recorded_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (branch_id, date_str, hour_slot, int(revenue_amount), now),
        )
        rid = cursor.lastrowid
        await conn.commit()
    return {
        "id": rid,
        "branch_id": branch_id,
        "date_str": date_str,
        "hour_slot": hour_slot,
        "revenue_amount": int(revenue_amount),
        "recorded_at": now,
    }


async def get_network_analytics(
    actor,
    date_from: str,
    date_to: str,
    period_month: str,
    fot_threshold_pct: float = 35.0,
) -> dict:
    """Сводная аналитика сети для ops_director / owner / superadmin:

    - ФОТ по сети и по каждому филиалу;
    - Выработка на чел.-час = Выручка / Отработанные часы;
    - Доля ФОТ в выручке = (ФОТ / Выручка) * 100%;
    - Сигналы нерационального расхода ФОТ (просадки выручки при избытке персонала);
    - Выполнение планов продаж;
    - Точная статистика опозданий (кто и на сколько минут) vs вовремя;
    - Лидерборд филиалов.
    """
    require_permission(actor, Permission.VIEW_NETWORK_ANALYTICS)
    _validate_month(period_month)
    try:
        date.fromisoformat(date_from)
        date.fromisoformat(date_to)
    except ValueError as exc:
        raise ValidationDomainError("Некорректный диапазон дат.") from exc

    async with db.open_db() as conn:
        async with conn.execute("SELECT id, code, name FROM branches WHERE is_active = 1 ORDER BY id") as cur:
            branches = [dict(r) for r in await cur.fetchall()]

        async with conn.execute(
            """
            SELECT branch_id, date_str,
                   COALESCE(SUM(accrued_pay), 0) AS fot,
                   COALESCE(SUM(actual_minutes), 0) AS actual_minutes,
                   COUNT(DISTINCT CASE WHEN actual_minutes > 0 THEN user_id END) AS staff_count
            FROM timesheets
            WHERE date_str >= ? AND date_str <= ?
            GROUP BY branch_id, date_str
            """,
            (date_from, date_to),
        ) as cur:
            ts_daily = await cur.fetchall()

        async with conn.execute(
            """
            SELECT branch_id, date_str, hour_slot, SUM(revenue_amount) AS rev
            FROM branch_revenue_logs
            WHERE date_str >= ? AND date_str <= ?
            GROUP BY branch_id, date_str, hour_slot
            """,
            (date_from, date_to),
        ) as cur:
            rev_rows = await cur.fetchall()

        async with conn.execute(
            """
            SELECT sp.branch_id, sp.user_id, sp.target_amount, sp.actual_amount,
                   COALESCE((SELECT sr.bonus_percent_bp FROM staffing_rates sr
                             WHERE sr.user_id = sp.user_id ORDER BY sr.effective_from DESC, sr.id DESC LIMIT 1), 0) AS bp
            FROM sales_plans sp
            WHERE sp.period_month = ?
            """,
            (period_month,),
        ) as cur:
            plan_rows = await cur.fetchall()

        async with conn.execute(
            """
            SELECT branch_id, COALESCE(SUM(bonus_amount), 0) AS top1_bonus
            FROM weekly_efficiency
            WHERE week_start >= ? AND week_start <= ? AND is_top1_bonus = 1
            GROUP BY branch_id
            """,
            (date_from, date_to),
        ) as cur:
            top1_by_branch = {r["branch_id"]: r["top1_bonus"] for r in await cur.fetchall()}

        async with conn.execute(
            """
            SELECT
                a.user_id,
                u.full_name,
                u.branch_id,
                u.branch AS branch_name,
                a.date_str,
                a.ts,
                s.shift_time
            FROM attendance a
            JOIN users u ON u.telegram_id = a.user_id
            LEFT JOIN schedules s ON s.user_id = a.user_id AND s.date_str = a.date_str
            WHERE a.date_str >= ? AND a.date_str <= ?
            ORDER BY a.date_str DESC, u.full_name
            """,
            (date_from, date_to),
        ) as cur:
            att_rows = await cur.fetchall()

    # Агрегация выручки по (branch_id, date_str) и почасовых слотов
    rev_by_branch_day: dict[tuple[int, str], int] = {}
    hourly_rev_by_branch: dict[int, list[dict]] = {}
    for r in rev_rows:
        bid, d_str, h_slot, rev = r["branch_id"], r["date_str"], r["hour_slot"], r["rev"]
        rev_by_branch_day[(bid, d_str)] = rev_by_branch_day.get((bid, d_str), 0) + rev
        if h_slot is not None:
            hourly_rev_by_branch.setdefault(bid, []).append({"date_str": d_str, "hour_slot": h_slot, "revenue": rev})

    ts_by_branch_day = {(r["branch_id"], r["date_str"]): dict(r) for r in ts_daily}

    plans_by_branch: dict[int, dict] = {}
    bonus_by_branch: dict[int, int] = {}
    for p in plan_rows:
        bid = p["branch_id"]
        st = plans_by_branch.setdefault(bid, {"count": 0, "target_sum": 0, "actual_sum": 0, "overachievers": 0})
        st["count"] += 1
        st["target_sum"] += p["target_amount"]
        st["actual_sum"] += p["actual_amount"]
        if p["target_amount"] > 0 and p["actual_amount"] >= p["target_amount"]:
            st["overachievers"] += 1
        bonus_by_branch[bid] = bonus_by_branch.get(bid, 0) + compute_sales_bonus(p["actual_amount"], p["bp"])

    # Опоздания с точными минутами
    on_time_count = 0
    late_employees = []
    late_by_branch: dict[int, dict] = {}
    for a in att_rows:
        bid = a["branch_id"]
        b_stat = late_by_branch.setdefault(bid, {"on_time": 0, "late": 0, "late_minutes": 0})
        start_m = shift_start_minute(a["shift_time"])
        late_m = 0
        if start_m is not None:
            arr_dt = datetime.fromtimestamp(a["ts"])
            late_m = max(0, arr_dt.hour * 60 + arr_dt.minute - start_m)
        if late_m > 0:
            b_stat["late"] += 1
            b_stat["late_minutes"] += late_m
            late_employees.append(
                {
                    "user_id": a["user_id"],
                    "full_name": a["full_name"],
                    "branch_id": bid,
                    "branch_name": a["branch_name"],
                    "date_str": a["date_str"],
                    "late_minutes": late_m,
                }
            )
        else:
            on_time_count += 1
            b_stat["on_time"] += 1

    branch_summaries = []
    irrational_alerts = []

    for b in branches:
        bid = b["id"]
        b_days = sorted({d for (b_id, d) in set(ts_by_branch_day) | set(rev_by_branch_day) if b_id == bid})
        b_base_fot = sum(ts_by_branch_day.get((bid, d), {}).get("fot", 0) for d in b_days)
        b_mins = sum(ts_by_branch_day.get((bid, d), {}).get("actual_minutes", 0) for d in b_days)
        b_rev = sum(rev_by_branch_day.get((bid, d), 0) for d in b_days)
        b_bonuses = bonus_by_branch.get(bid, 0) + top1_by_branch.get(bid, 0)
        b_total_fot = b_base_fot + b_bonuses
        b_hours = round(b_mins / 60.0, 2)
        b_output = round(b_rev / b_hours, 2) if b_hours > 0 else 0.0
        b_fot_pct = round((b_total_fot / b_rev) * 100.0, 2) if b_rev > 0 else (100.0 if b_total_fot > 0 else 0.0)

        # Почасовой/дневной расчёт просадок выработки и нерационального ФОТ
        day_outputs = []
        day_records = []
        for d in b_days:
            t_info = ts_by_branch_day.get((bid, d), {})
            d_fot = t_info.get("fot", 0)
            d_mins = t_info.get("actual_minutes", 0)
            d_staff = t_info.get("staff_count", 0)
            d_rev = rev_by_branch_day.get((bid, d), 0)
            d_hours = d_mins / 60.0
            d_out = (d_rev / d_hours) if d_hours > 0 else 0.0
            d_fot_pct = ((d_fot / d_rev) * 100.0) if d_rev > 0 else (100.0 if d_fot > 0 else 0.0)
            if d_hours > 0 and d_rev > 0:
                day_outputs.append(d_out)
            day_records.append((d, d_staff, d_rev, d_fot, d_hours, d_out, d_fot_pct))

        median_day_output = compute_median(day_outputs)
        for d, d_staff, d_rev, d_fot, d_hours, d_out, d_fot_pct in day_records:
            reasons = []
            if d_hours > 0 and d_rev == 0 and d_fot > 0:
                reasons.append("Нулевая выручка при оплачиваемых сменах")
            if d_fot_pct > fot_threshold_pct and d_fot > 0:
                reasons.append(f"Доля ФОТ {round(d_fot_pct, 1)}% > порога {fot_threshold_pct}%")
            if median_day_output > 0 and d_hours > 0 and d_staff >= 2 and d_out < 0.5 * median_day_output:
                reasons.append("Низкая выработка на чел.-час при избытке сотрудников")
            if reasons:
                irrational_alerts.append(
                    {
                        "branch_id": bid,
                        "branch_name": b["name"],
                        "date_str": d,
                        "hour_slot": None,
                        "staff_count": d_staff,
                        "revenue_amount": d_rev,
                        "fot_amount": d_fot,
                        "worked_hours": round(d_hours, 2),
                        "output_per_person_hour": round(d_out, 2),
                        "fot_share_percent": round(d_fot_pct, 2),
                        "reason": "; ".join(reasons),
                    }
                )

        p_stat = plans_by_branch.get(bid, {"count": 0, "target_sum": 0, "actual_sum": 0, "overachievers": 0})
        l_stat = late_by_branch.get(bid, {"on_time": 0, "late": 0, "late_minutes": 0})
        b_checkins = l_stat["on_time"] + l_stat["late"]
        b_on_time_pct = round((l_stat["on_time"] / b_checkins) * 100.0, 1) if b_checkins > 0 else 100.0
        b_plan_pct = round((p_stat["actual_sum"] / p_stat["target_sum"]) * 100.0, 1) if p_stat["target_sum"] > 0 else 0.0

        branch_summaries.append(
            {
                "branch_id": bid,
                "branch_name": b["name"],
                "revenue_amount": b_rev,
                "fot_base": b_base_fot,
                "fot_bonuses": b_bonuses,
                "fot_total": b_total_fot,
                "worked_person_hours": b_hours,
                "output_per_person_hour": b_output,
                "fot_share_percent": b_fot_pct,
                "plans_count": p_stat["count"],
                "plans_target_sum": p_stat["target_sum"],
                "plans_actual_sum": p_stat["actual_sum"],
                "plan_completion_percent": b_plan_pct,
                "overachievers_count": p_stat["overachievers"],
                "on_time_count": l_stat["on_time"],
                "late_count": l_stat["late"],
                "on_time_percent": b_on_time_pct,
            }
        )

    branch_leaderboard = sorted(
        branch_summaries,
        key=lambda x: (-x["output_per_person_hour"], -x["revenue_amount"], x["fot_share_percent"], x["branch_id"]),
    )

    total_rev = sum(b["revenue_amount"] for b in branch_summaries)
    total_fot = sum(b["fot_total"] for b in branch_summaries)
    total_hours = round(sum(b["worked_person_hours"] for b in branch_summaries), 2)
    total_checkins = on_time_count + len(late_employees)

    return {
        "date_from": date_from,
        "date_to": date_to,
        "period_month": period_month,
        "network_totals": {
            "revenue_amount": total_rev,
            "fot_total": total_fot,
            "worked_person_hours": total_hours,
            "output_per_person_hour": round(total_rev / total_hours, 2) if total_hours > 0 else 0.0,
            "fot_share_percent": round((total_fot / total_rev) * 100.0, 2) if total_rev > 0 else (100.0 if total_fot > 0 else 0.0),
        },
        "plans_summary": {
            "plans_count": sum(b["plans_count"] for b in branch_summaries),
            "plans_target_sum": sum(b["plans_target_sum"] for b in branch_summaries),
            "plans_actual_sum": sum(b["plans_actual_sum"] for b in branch_summaries),
            "overachievers_count": sum(b["overachievers_count"] for b in branch_summaries),
        },
        "lateness_summary": {
            "total_checkins": total_checkins,
            "on_time_count": on_time_count,
            "on_time_percent": round((on_time_count / total_checkins) * 100.0, 1) if total_checkins > 0 else 100.0,
            "late_count": len(late_employees),
            "total_late_minutes": sum(e["late_minutes"] for e in late_employees),
            "late_employees": late_employees,
        },
        "irrational_fot_alerts": irrational_alerts,
        "branch_leaderboard": branch_leaderboard,
    }
