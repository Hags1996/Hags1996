"""Календарь, заявки, Live Status «кто на смене» и автоназначение смены по QR."""
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import hashlib
import hmac
import json
import math
import re
import time

import db
import geo
import qr
import shifts
from core import ConflictError, NotFoundError, PermissionDeniedError, ValidationDomainError
from core.ai_hooks import DomainEvent, event_bus
from core.permissions import (
    Permission,
    can_decide_request,
    has_permission,
    is_active_user,
    require_permission,
)

DEFAULT_SHIFT_TEMPLATES: tuple[str, ...] = (
    "08:00 - 16:00",
    "09:00 - 18:00",
    "14:00 - 22:00",
    "08:00 - 20:00",
)

_SHIFT_TIME_RE = re.compile(r"^(\d{2}):(\d{2}) - (\d{2}):(\d{2})$")
_SUPERVISOR_ROLES = frozenset({
    db.ROLE_MANAGER,
    db.ROLE_BRANCH_ADMIN,
    db.ROLE_OWNER,
    db.ROLE_SUPERADMIN,
})


@dataclass(frozen=True, slots=True)
class ShiftPrediction:
    shift_time: str
    confidence: float
    reason: str
    scores: dict[str, float]


def shift_start_minute(shift_time: str | None) -> int | None:
    parsed = shifts.parse_shift(shift_time or "")
    if not parsed or parsed == shifts.DAY_OFF:
        return None
    m = _SHIFT_TIME_RE.match(parsed)
    if not m:
        return None
    return int(m.group(1)) * 60 + int(m.group(2))


def shift_interval_minutes(shift_time: str | None) -> tuple[int, int] | None:
    """Возвращает (start_min, end_min) от полуночи; для ночной смены end_min > 1440."""
    parsed = shifts.parse_shift(shift_time or "")
    if not parsed or parsed == shifts.DAY_OFF:
        return None
    m = _SHIFT_TIME_RE.match(parsed)
    if not m:
        return None
    start = int(m.group(1)) * 60 + int(m.group(2))
    end = int(m.group(3)) * 60 + int(m.group(4))
    if end <= start:
        end += 1440
    return start, end


def checkin_note(shift_time: str | None, arrived: datetime) -> str:
    """Пометка к отметке: «опоздание N мин», «вне графика» или пусто."""
    if shift_time is None:
        return "вне графика"
    shift = shifts.parse_shift(shift_time)
    if shift == shifts.DAY_OFF:
        return "вне графика"
    if shift is None:
        return ""
    start = shift_start_minute(shift)
    if start is None:
        return ""
    late = arrived.hour * 60 + arrived.minute - start
    return f"опоздание {late} мин" if late > 0 else ""


def is_shift_mismatched(
    existing_shift: str | None,
    arrival_dt: datetime,
    early_tolerance_min: int = 90,
    late_tolerance_min: int = 180,
) -> bool:
    """Определяет, отсутствует ли смена, стоит выходной или приход сильно не совпадает с планом."""
    if existing_shift is None:
        return True
    parsed = shifts.parse_shift(existing_shift)
    if parsed == shifts.DAY_OFF:
        return True
    start = shift_start_minute(parsed)
    if start is None:
        return False
    arrival_min = arrival_dt.hour * 60 + arrival_dt.minute
    delta = ((arrival_min - start + 720) % 1440) - 720
    return delta < -early_tolerance_min or delta > late_tolerance_min


def predict_most_probable_shift(
    user_history,
    branch_templates: list[str] | tuple[str, ...] | None,
    arrival_dt: datetime,
    weekday: int | None = None,
) -> ShiftPrediction:
    """Детерминированная байесовская оценка наиболее вероятной смены при QR-скане.

    Учитывает:
    1. Временную близость начала смены к arrival_dt (допуск раннего прихода до 60 мин,
       гауссово затухание штрафа по минутам разницы).
    2. Априорную частоту шаблона в истории сотрудника (с Laplace smoothing и двойным весом
       совпадения дня недели weekday).
    """
    target_weekday = arrival_dt.weekday() if weekday is None else int(weekday) % 7
    arrival_min = arrival_dt.hour * 60 + arrival_dt.minute

    normalized_templates: list[str] = []
    seen = set()
    for raw in (branch_templates or DEFAULT_SHIFT_TEMPLATES):
        norm = shifts.parse_shift(str(raw))
        if norm and norm != shifts.DAY_OFF and norm not in seen:
            seen.add(norm)
            normalized_templates.append(norm)

    total_counts: dict[str, int] = {}
    weekday_counts: dict[str, int] = {}
    total_valid = 0
    total_weekday_valid = 0

    for item in user_history or ():
        if isinstance(item, tuple):
            date_str, raw_shift = item[0], item[1]
        else:
            date_str, raw_shift = item["date_str"], item["shift_time"]
        norm = shifts.parse_shift(str(raw_shift or ""))
        if not norm or norm == shifts.DAY_OFF:
            continue
        if norm not in seen and not branch_templates:
            seen.add(norm)
            normalized_templates.append(norm)
        total_counts[norm] = total_counts.get(norm, 0) + 1
        total_valid += 1
        try:
            wd = date.fromisoformat(str(date_str)).weekday()
        except ValueError:
            wd = -1
        if wd == target_weekday:
            weekday_counts[norm] = weekday_counts.get(norm, 0) + 1
            total_weekday_valid += 1

    if not normalized_templates:
        normalized_templates = list(DEFAULT_SHIFT_TEMPLATES)

    alpha = 1.0
    sigma_min = 45.0
    k = len(normalized_templates)
    global_denom = total_valid + alpha * k
    wd_alpha = 0.5
    wd_denom = total_weekday_valid + wd_alpha * k

    raw_scores: dict[str, float] = {}
    for tpl in normalized_templates:
        start = shift_start_minute(tpl)
        if start is None:
            continue
        delta = ((arrival_min - start + 720) % 1440) - 720
        if -60 <= delta < 0:
            eff_diff = abs(delta) * 0.5
        elif delta < -60:
            eff_diff = 30.0 + (abs(delta) - 60) * 1.5
        else:
            eff_diff = float(delta)
        time_likelihood = math.exp(-0.5 * (eff_diff / sigma_min) ** 2)
        global_prior = (total_counts.get(tpl, 0) + alpha) / global_denom
        if total_weekday_valid > 0:
            wd_prior = (weekday_counts.get(tpl, 0) + wd_alpha) / wd_denom
            prior = 0.7 * wd_prior + 0.3 * global_prior
        else:
            prior = global_prior
        raw_scores[tpl] = prior * (time_likelihood + 1e-6)

    total_score = sum(raw_scores.values()) or 1.0
    probs = {tpl: round(val / total_score, 4) for tpl, val in raw_scores.items()}
    best_tpl = max(raw_scores.keys(), key=lambda t: (raw_scores[t], -abs(((arrival_min - (shift_start_minute(t) or 0) + 720) % 1440) - 720)))
    best_conf = probs[best_tpl]

    reason = (
        "by_history_and_time"
        if total_counts.get(best_tpl, 0) > 0
        else "by_arrival_proximity"
    )
    return ShiftPrediction(
        shift_time=best_tpl,
        confidence=best_conf,
        reason=reason,
        scores=probs,
    )


def _branch_templates_from_info(info_json: str | None) -> list[str]:
    if not info_json:
        return list(DEFAULT_SHIFT_TEMPLATES)
    try:
        data = json.loads(info_json)
    except ValueError:
        return list(DEFAULT_SHIFT_TEMPLATES)
    templates = data.get("shift_templates") if isinstance(data, dict) else None
    if isinstance(templates, list) and templates:
        valid = [shifts.parse_shift(str(t)) for t in templates]
        clean = [t for t in valid if t and t != shifts.DAY_OFF]
        if clean:
            return clean
    return list(DEFAULT_SHIFT_TEMPLATES)


async def process_qr_checkin(
    user_id: int,
    qr_secret: str,
    payload: str,
    dev_token: str,
    ts: int,
    lat: float | None = None,
    lon: float | None = None,
    acc: float | None = None,
    consent_version: str = "2026-12-01",
    auto_assign_shift: bool = True,
    branch_templates: list[str] | None = None,
) -> dict:
    """Полный сценарий QR-отметки (используется REST API и может вызываться ботом)."""
    if not qr_secret:
        raise ValidationDomainError("Отметка не настроена (отсутствует QR_SECRET_KEY).")
    user = await db.get_user(user_id)
    if not is_active_user(user):
        raise PermissionDeniedError("Пользователь не найден или неактивен.")

    parsed = qr.parse_payload(payload)
    if not parsed:
        raise ValidationDomainError("Код QR не распознан.")
    branch_code, code = parsed
    if not qr.verify(qr_secret, branch_code, code, ts):
        raise ValidationDomainError("Код QR устарел.")

    branch_row = await db.get_branch_by_code(branch_code)
    if not branch_row or not branch_row["is_active"]:
        raise NotFoundError("Филиал QR-кода не найден.")
    if branch_row["name"] != user["branch"]:
        raise PermissionDeniedError(
            f"QR-код принадлежит филиалу «{branch_row['name']}», а вы закреплены за «{user['branch']}»."
        )

    if not await db.has_consent(user_id, consent_version):
        raise PermissionDeniedError("Требуется согласие на обработку данных отметки.")

    if not isinstance(dev_token, str) or not re.fullmatch(r"[0-9a-f]{64}", dev_token):
        raise ValidationDomainError("Некорректная метка устройства.")
    dev_hash = hmac.new(qr_secret.encode(), dev_token.encode(), hashlib.sha256).hexdigest()
    if not await db.bind_device(user_id, dev_hash, ts):
        raise PermissionDeniedError("Отметка разрешена только с привязанного устройства.")

    point = await db.get_branch_point(branch_row["name"])
    if point is None:
        geo_m, geo_acc, geo_note = None, None, geo.GEO_NO_POINT
    elif (
        type(lat) not in (int, float)
        or type(lon) not in (int, float)
        or not geo.valid_point(lat, lon)
    ):
        geo_m, geo_acc, geo_note = None, None, geo.GEO_MISSING
    else:
        clean_acc = (
            acc
            if isinstance(acc, (int, float))
            and not isinstance(acc, bool)
            and 0 <= acc <= 1_000_000_000
            else None
        )
        geo_m, geo_acc, geo_note = geo.assess(
            point["lat"], point["lon"], float(lat), float(lon), clean_acc
        )

    arrived = datetime.fromtimestamp(ts)
    date_str = arrived.date().isoformat()
    history_from = (arrived.date() - timedelta(days=60)).isoformat()
    templates = branch_templates or _branch_templates_from_info(branch_row["info_json"])

    prediction: ShiftPrediction | None = None
    original_shift: str | None = None
    assigned_shift: str | None = None

    async with db.open_db() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        try:
            async with conn.execute(
                "SELECT ts FROM attendance WHERE user_id = ? AND date_str = ? ORDER BY ts LIMIT 1",
                (user_id, date_str),
            ) as cur:
                existing_att = await cur.fetchone()
            if existing_att is not None:
                await conn.rollback()
                raise ConflictError(f"Вы уже отметились в {datetime.fromtimestamp(existing_att[0]):%H:%M}.")

            async with conn.execute(
                "SELECT shift_time FROM schedules WHERE user_id = ? AND date_str = ?",
                (user_id, date_str),
            ) as cur:
                sched_row = await cur.fetchone()
            original_shift = sched_row["shift_time"] if sched_row else None
            effective_shift = original_shift

            if auto_assign_shift and is_shift_mismatched(original_shift, arrived):
                async with conn.execute(
                    "SELECT date_str, shift_time FROM schedules "
                    "WHERE user_id = ? AND date_str >= ? AND date_str < ? ORDER BY date_str",
                    (user_id, history_from, date_str),
                ) as hcur:
                    history = await hcur.fetchall()
                prediction = predict_most_probable_shift(history, templates, arrived, arrived.weekday())
                effective_shift = prediction.shift_time
                assigned_shift = effective_shift
                await conn.execute(db._UPSERT_SHIFT_SQL, (user_id, date_str, effective_shift))
                await conn.execute(
                    "UPDATE schedule_requests SET status = ? WHERE user_id = ? AND date_str = ? AND status = ?",
                    (db.REQUEST_SUPERSEDED, user_id, date_str, db.REQUEST_PENDING),
                )
                await conn.execute(
                    "INSERT INTO audit_events (event_type, actor_id, branch_id, payload_json, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (
                        "AutoShiftAssigned",
                        user_id,
                        branch_row["id"],
                        json.dumps(
                            {
                                "date_str": date_str,
                                "original_shift": original_shift,
                                "predicted_shift": effective_shift,
                                "confidence": prediction.confidence,
                                "reason": prediction.reason,
                            },
                            ensure_ascii=False,
                            separators=(",", ":"),
                        ),
                        ts,
                    ),
                )

            note = checkin_note(effective_shift, arrived)
            cursor = await conn.execute(
                "INSERT INTO attendance (user_id, branch, ts, date_str, note, geo_m, geo_acc, geo_note) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (user_id, branch_row["name"], ts, date_str, note, geo_m, geo_acc, geo_note),
            )
            att_id = cursor.lastrowid
            await conn.commit()
        except BaseException:
            await conn.rollback()
            raise

    await event_bus.publish(
        DomainEvent(
            event_type="ShiftStarted",
            actor_id=user_id,
            branch_id=branch_row["id"],
            payload={
                "attendance_id": att_id,
                "date_str": date_str,
                "shift_time": assigned_shift or original_shift,
                "auto_assigned": prediction is not None,
                "note": note,
                "geo_note": geo_note,
            },
            created_at=ts,
        )
    )

    return {
        "attendance_id": att_id,
        "branch_id": branch_row["id"],
        "branch": branch_row["name"],
        "date_str": date_str,
        "arrived_at": ts,
        "shift_time": assigned_shift or original_shift,
        "auto_assigned": prediction is not None,
        "confidence": prediction.confidence if prediction else None,
        "original_shift": original_shift,
        "note": note,
        "geo_m": geo_m,
        "geo_acc": geo_acc,
        "geo_note": geo_note,
    }


async def add_colleague_link(actor, user_id: int, colleague_id: int, branch_id: int, now_ts: int | None = None):
    require_permission(actor, Permission.MANAGE_BRANCH_STAFF_STATUS, target_branch_id=branch_id)
    if user_id == colleague_id:
        raise ValidationDomainError("Нельзя связать сотрудника с самим собой.")
    ts = int(time.time()) if now_ts is None else int(now_ts)
    async with db.open_db() as conn:
        await conn.execute(
            "INSERT OR IGNORE INTO colleague_links (user_id, colleague_id, branch_id, created_at) "
            "VALUES (?, ?, ?, ?)",
            (user_id, colleague_id, branch_id, ts),
        )
        await conn.execute(
            "INSERT OR IGNORE INTO colleague_links (user_id, colleague_id, branch_id, created_at) "
            "VALUES (?, ?, ?, ?)",
            (colleague_id, user_id, branch_id, ts),
        )
        await conn.commit()


async def add_manager_team_link(actor, manager_id: int, worker_id: int, branch_id: int, now_ts: int | None = None):
    require_permission(actor, Permission.MANAGE_MANAGER_TEAM, target_branch_id=branch_id)
    ts = int(time.time()) if now_ts is None else int(now_ts)
    async with db.open_db() as conn:
        await conn.execute(
            "INSERT OR IGNORE INTO manager_team_links (manager_id, worker_id, branch_id, created_at) "
            "VALUES (?, ?, ?, ?)",
            (manager_id, worker_id, branch_id, ts),
        )
        await conn.commit()


async def get_live_status(actor, branch_id: int, now_dt: datetime | None = None) -> dict:
    """«Кто сейчас на смене» — одним SQL-запросом с учётом прав и видимости коллег."""
    require_permission(actor, Permission.VIEW_LIVE_STATUS_BRANCH, target_branch_id=branch_id)
    branch = await db.get_branch(branch_id)
    if not branch:
        raise NotFoundError("Филиал не найден.")

    now = now_dt or datetime.now()
    today_str = now.date().isoformat()
    now_min = now.hour * 60 + now.minute

    async with db.open_db() as conn:
        async with conn.execute(
            """
            SELECT
                u.telegram_id,
                u.full_name,
                u.position,
                u.role,
                s.shift_time,
                a.ts AS arrived_ts,
                a.note AS arrival_note,
                a.geo_note AS geo_note
            FROM users u
            LEFT JOIN schedules s ON s.user_id = u.telegram_id AND s.date_str = ?
            LEFT JOIN attendance a ON a.user_id = u.telegram_id AND a.date_str = ?
            WHERE (u.branch_id = ? OR u.branch = ?) AND u.status = ?
            ORDER BY u.full_name
            """,
            (today_str, today_str, branch_id, branch["name"], db.USER_ACTIVE),
        ) as cur:
            rows = await cur.fetchall()

        async with conn.execute(
            "SELECT colleague_id FROM colleague_links WHERE user_id = ? AND branch_id = ?",
            (actor["telegram_id"], branch_id),
        ) as ccur:
            explicit_colleagues = {r[0] for r in await ccur.fetchall()}

    see_all = has_permission(actor, Permission.VIEW_LIVE_STATUS_ALL)
    actor_shift = None
    for r in rows:
        if r["telegram_id"] == actor["telegram_id"]:
            actor_shift = shift_interval_minutes(r["shift_time"])
            break

    items = []
    counts = {"on_shift": 0, "late": 0, "upcoming": 0, "day_off": 0, "unscheduled": 0, "supervisors_on_shift": 0}

    for r in rows:
        tid = r["telegram_id"]
        is_mgmt = r["role"] in _SUPERVISOR_ROLES
        shift_time = r["shift_time"]
        arrived_ts = r["arrived_ts"]
        late_minutes = 0

        if arrived_ts is not None:
            status = "on_shift"
            start = shift_start_minute(shift_time)
            if start is not None:
                arr_dt = datetime.fromtimestamp(arrived_ts)
                late_minutes = max(0, arr_dt.hour * 60 + arr_dt.minute - start)
        elif shift_time == shifts.DAY_OFF:
            status = "day_off"
        elif shift_time is None:
            status = "unscheduled"
        else:
            interval = shift_interval_minutes(shift_time)
            if interval and now_min > interval[0]:
                status = "late"
                late_minutes = now_min - interval[0]
            else:
                status = "upcoming"

        counts[status] += 1
        if is_mgmt and status == "on_shift":
            counts["supervisors_on_shift"] += 1

        if not see_all:
            is_self = tid == actor["telegram_id"]
            is_colleague = tid in explicit_colleagues
            if not explicit_colleagues and not is_self and not is_mgmt and actor_shift is not None:
                other_iv = shift_interval_minutes(shift_time)
                if other_iv and not (other_iv[1] <= actor_shift[0] or actor_shift[1] <= other_iv[0]):
                    is_colleague = True
            if not (is_self or is_mgmt or is_colleague):
                continue

        items.append(
            {
                "user_id": tid,
                "full_name": r["full_name"],
                "position": r["position"],
                "role": r["role"],
                "is_management": is_mgmt,
                "status": status,
                "shift_time": shift_time,
                "arrived_ts": arrived_ts,
                "late_minutes": late_minutes,
                "geo_note": r["geo_note"] or "",
            }
        )

    return {
        "branch_id": branch_id,
        "branch_name": branch["name"],
        "date_str": today_str,
        "counts": counts,
        "employees": items,
    }


async def get_hybrid_calendar(
    actor,
    target_user_id: int,
    date_from: str,
    date_to: str,
    today: date | None = None,
) -> dict:
    """Гибрид календаря и графика: смены периода + текущая неделя + заявки + комментарии."""
    today = today or shifts._today()
    target = await db.get_user(target_user_id)
    if not target:
        raise NotFoundError("Сотрудник не найден.")
    if int(actor["telegram_id"]) != int(target_user_id):
        require_permission(
            actor,
            Permission.VIEW_BRANCH_SCHEDULE,
            target_branch_id=target["branch_id"],
            target_branch_name=target["branch"],
        )
    else:
        require_permission(actor, Permission.VIEW_OWN_SCHEDULE)

    week_monday = today - timedelta(days=today.weekday())
    week_sunday = week_monday + timedelta(days=6)
    query_from = min(date_from, week_monday.isoformat())
    query_to = max(date_to, week_sunday.isoformat())

    async with db.open_db() as conn:
        async with conn.execute(
            "SELECT id, date_str, shift_time FROM schedules "
            "WHERE user_id = ? AND date_str >= ? AND date_str <= ? ORDER BY date_str",
            (target_user_id, query_from, query_to),
        ) as scur:
            sched_rows = await scur.fetchall()

        async with conn.execute(
            "SELECT date_str, ts, note, geo_note FROM attendance "
            "WHERE user_id = ? AND date_str >= ? AND date_str <= ?",
            (target_user_id, query_from, query_to),
        ) as acur:
            att_map = {r["date_str"]: dict(r) for r in await acur.fetchall()}

        async with conn.execute(
            "SELECT id, date_str, desired_time, status FROM schedule_requests "
            "WHERE user_id = ? AND date_str >= ? AND date_str <= ? ORDER BY id DESC",
            (target_user_id, query_from, query_to),
        ) as rcur:
            req_rows = [dict(r) for r in await rcur.fetchall()]

    shift_map = {r["date_str"]: {"shift_id": r["id"], "shift_time": r["shift_time"]} for r in sched_rows}

    week_strip = []
    for i in range(7):
        d_iso = (week_monday + timedelta(days=i)).isoformat()
        info = shift_map.get(d_iso)
        week_strip.append(
            {
                "date_str": d_iso,
                "is_today": d_iso == today.isoformat(),
                "shift_id": info["shift_id"] if info else None,
                "shift_time": info["shift_time"] if info else None,
                "attendance": att_map.get(d_iso),
            }
        )

    days_list = [
        {
            "date_str": r["date_str"],
            "shift_id": r["id"],
            "shift_time": r["shift_time"],
            "attendance": att_map.get(r["date_str"]),
        }
        for r in sched_rows
        if date_from <= r["date_str"] <= date_to
    ]

    return {
        "user_id": target_user_id,
        "branch_id": target["branch_id"],
        "branch": target["branch"],
        "today": today.isoformat(),
        "week_strip": week_strip,
        "shifts": days_list,
        "requests": req_rows,
    }


async def create_shift_requests(actor, dates: list[str], desired_time: str) -> list[int]:
    require_permission(actor, Permission.REQUEST_SCHEDULE_CHANGE)
    norm_shift = shifts.parse_shift(desired_time)
    if not norm_shift:
        raise ValidationDomainError("Некорректный формат смены.")
    if not dates or len(dates) > 7:
        raise ValidationDomainError("Период заявки от 1 до 7 дней.")
    today = shifts._today()
    for d in dates:
        try:
            parsed_d = date.fromisoformat(d)
        except ValueError as exc:
            raise ValidationDomainError(f"Некорректная дата: {d}") from exc
        if parsed_d < today or parsed_d > today + timedelta(days=366):
            raise ValidationDomainError("Дата заявки вне допустимого диапазона.")

    ids = []
    for d in dates:
        req_id = await db.create_request(actor["telegram_id"], d, norm_shift)
        ids.append(req_id)
    return ids


async def decide_shift_request(actor, req_id: int, approve: bool) -> dict:
    info = await db.get_request_info(req_id)
    if not info:
        raise NotFoundError("Заявка не найдена.")
    allowed, reason = can_decide_request(actor, info["user_id"], info["branch"])
    if not allowed:
        raise PermissionDeniedError(reason)
    req = await db.decide_request(req_id, approve)
    if not req:
        raise ConflictError("Заявка уже обработана.")
    return dict(req)


async def set_employee_shift(actor, target_user_id: int, date_str: str, shift_time: str) -> int:
    try:
        date.fromisoformat(date_str)
    except ValueError as exc:
        raise ValidationDomainError("Некорректная дата.") from exc
    norm = shifts.parse_shift(shift_time)
    if not norm:
        raise ValidationDomainError("Некорректный формат смены.")
    target = await db.get_user(target_user_id)
    if not target:
        raise NotFoundError("Сотрудник не найден.")
    require_permission(
        actor,
        Permission.EDIT_BRANCH_SCHEDULE,
        target_branch_id=target["branch_id"],
        target_branch_name=target["branch"],
    )
    if target["status"] != db.USER_ACTIVE:
        raise ConflictError("Сотрудник неактивен.")
    return await db.set_shift(target_user_id, date_str, norm)
