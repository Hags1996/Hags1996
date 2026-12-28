"""Юнит-тесты доменного ядра (core/): математика, RBAC, автосмена, ФОТ, табель, ИИ-хуки."""
from datetime import datetime, timedelta
import sqlite3

import pytest

import bot as B
import db
import qr
from conftest import ADMIN_ID, FIXED_TODAY, run
from core import ConflictError, InviteInvalidError, PermissionDeniedError, ValidationDomainError
from core.ai_hooks import DefaultKnowledgeAssistant, DomainEvent, event_bus
from core.analytics import (
    compute_median,
    compute_sales_bonus,
    get_manager_team_efficiency,
    get_network_analytics,
    get_weekly_branch_stats,
    get_worker_compensation_overview,
    record_branch_revenue,
    set_sales_plan,
    update_sales_actual,
)
from core.comments import create_comment, list_comments
from core.hr import (
    adjust_or_verify_timesheet,
    compute_accrued_pay,
    compute_shift_duration_minutes,
    generate_timesheets,
    get_staffing_rates,
    is_waiter_position,
    set_staffing_rate,
)
from core.knowledge import complete_checklist_item, get_checklist_with_status, list_knowledge, seed_default_knowledge
from core.onboarding import INVITE_TTL_24H, create_invite_link, hash_invite_token, redeem_invite_token, setup_branch_by_admin
from core.permissions import Permission, can_decide_request, has_permission, require_permission
from core.schedules import (
    add_colleague_link,
    add_manager_team_link,
    get_live_status,
    predict_most_probable_shift,
    process_qr_checkin,
)

SECRET = "unit-test-qr-secret"


def at(hour: int, minute: int = 0, day=FIXED_TODAY) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, 0)


@pytest.fixture
def env_db():
    run(db.init_db(ADMIN_ID, today=FIXED_TODAY))
    abaya = run(db.get_branch_by_name("Абая"))
    gagarina = run(db.get_branch_by_name("Гагарина"))
    users = [
        (201, "Бариста Абая 1", "Абая", "Бариста", db.ROLE_WORKER),
        (202, "Бариста Абая 2", "Абая", "Бариста", db.ROLE_WORKER),
        (203, "Бариста Абая 3", "Абая", "Стажёр", db.ROLE_WORKER),
        (301, "Менеджер Абая", "Абая", "Менеджер", db.ROLE_MANAGER),
        (401, "Управ Абая", "Абая", "Управляющий", db.ROLE_BRANCH_ADMIN),
        (501, "Кадровик Сети", db.NO_BRANCH, "HR", db.ROLE_HR),
        (601, "Опер Директор", db.NO_BRANCH, "COO", db.ROLE_OPS_DIRECTOR),
        (701, "Владелец Сети", db.NO_BRANCH, "Owner", db.ROLE_OWNER),
        (801, "Бариста Гагарина", "Гагарина", "Бариста", db.ROLE_WORKER),
    ]
    for uid, name, branch, pos, role in users:
        run(db.add_user(uid, name, branch, pos, role, db.USER_ACTIVE))
    return {"abaya": abaya, "gagarina": gagarina}


# ---------------------------------------------------------------------
# 1. Математика медиан, бонусов и ФОТ
# ---------------------------------------------------------------------
def test_compute_median_edge_cases_and_outliers():
    assert compute_median([]) == 0.0
    assert compute_median([42]) == 42.0
    assert compute_median([10, 30, 20]) == 20.0
    assert compute_median([10, 20, 30, 40]) == 25.0
    # Выброс 10_000_000 не искажает медиану
    assert compute_median([100_000, 110_000, 120_000, 130_000, 10_000_000]) == 120_000.0


def test_sales_bonus_and_accrued_pay_math():
    assert compute_sales_bonus(400_000, 250) == 10_000  # 2.5% от 400 000 = 10 000
    assert compute_sales_bonus(0, 250) == 0
    assert compute_sales_bonus(100, 250) == 3  # 2.5 -> 3 half-up
    assert compute_shift_duration_minutes("09:00 - 18:00") == 540
    assert compute_shift_duration_minutes("22:00 - 06:00") == 480  # ночная смена
    assert compute_shift_duration_minutes("Выходной") == 0
    assert compute_accrued_pay("hourly", 2000, 540) == 18_000
    assert compute_accrued_pay("hourly", 2000, 510) == 17_000  # опоздание 30 мин уменьшило оплату
    assert compute_accrued_pay("per_shift", 15000, 480) == 15_000
    assert compute_accrued_pay("fixed_plus_bonus", 220_000, 480, worked_shifts_in_month=22) == 10_000


# ---------------------------------------------------------------------
# 2. Алгоритм автосмены predict_most_probable_shift
# ---------------------------------------------------------------------
def test_predict_shift_empty_history_uses_arrival_proximity():
    templates = ["08:00 - 16:00", "09:00 - 18:00", "14:00 - 22:00", "22:00 - 06:00"]
    assert predict_most_probable_shift([], templates, at(8, 5)).shift_time == "08:00 - 16:00"
    assert predict_most_probable_shift([], templates, at(8, 50)).shift_time == "09:00 - 18:00"
    assert predict_most_probable_shift([], templates, at(13, 45)).shift_time == "14:00 - 22:00"
    assert predict_most_probable_shift([], templates, at(21, 50)).shift_time == "22:00 - 06:00"


def test_predict_shift_uses_history_and_weekday():
    templates = ["08:00 - 16:00", "09:00 - 18:00", "14:00 - 22:00"]
    # Воскресенья (как FIXED_TODAY 2026-10-04) сотрудник всегда работал 09:00 - 18:00
    history = []
    for i in range(1, 20):
        d = FIXED_TODAY - timedelta(days=i)
        if d.weekday() == FIXED_TODAY.weekday():
            history.append((d.isoformat(), "09:00 - 18:00"))
        else:
            history.append((d.isoformat(), "08:00 - 16:00"))
    # Пришёл в 08:32 в воскресенье: ближе по времени почти посередине, но в воскресенье исторически 09:00 - 18:00
    pred = predict_most_probable_shift(history, templates, at(8, 32), weekday=FIXED_TODAY.weekday())
    assert pred.shift_time == "09:00 - 18:00"
    assert pred.reason == "by_history_and_time"
    assert 0.3 < pred.confidence <= 1.0


def test_qr_checkin_auto_assigns_shift_and_records_audit(env_db):
    abay_id = env_db["abaya"]["id"]
    run(db.set_branch_point("Абая", 43.2389, 76.8897, int(at(8, 0).timestamp())))
    run(db.agree_consent(201, "2026-12-01", int(at(8, 0).timestamp())))
    # Стоит Выходной на сегодня, но в истории работал 09:00 - 18:00
    run(db.set_shift(201, FIXED_TODAY.isoformat(), "Выходной"))
    for i in (7, 14, 21):
        run(db.set_shift(201, (FIXED_TODAY - timedelta(days=i)).isoformat(), "09:00 - 18:00"))

    ts = int(at(8, 55).timestamp())
    payload = qr.make_payload(SECRET, "abaya", ts)
    res = run(
        process_qr_checkin(
            201,
            SECRET,
            payload,
            "a1" * 32,
            ts,
            lat=43.2389,
            lon=76.8897,
            acc=10.0,
            auto_assign_shift=True,
        )
    )
    assert res["auto_assigned"] is True
    assert res["original_shift"] == "Выходной"
    assert res["shift_time"] == "09:00 - 18:00"
    assert res["confidence"] > 0.5
    assert res["geo_note"] == "на месте"
    assert run(db.get_user_schedule(201, FIXED_TODAY.isoformat(), FIXED_TODAY.isoformat()))[0]["shift_time"] == "09:00 - 18:00"
    events = run(db.get_audit_events("AutoShiftAssigned", abay_id))
    assert len(events) == 1
    assert '"original_shift":"Выходной"' in events[0]["payload_json"]


# ---------------------------------------------------------------------
# 3. RBAC и изоляция филиалов для всех 7 ролей
# ---------------------------------------------------------------------
def test_rbac_matrix_all_7_roles(env_db):
    users = {role: run(db.get_user(uid)) for role, uid in [
        (db.ROLE_WORKER, 201),
        (db.ROLE_MANAGER, 301),
        (db.ROLE_BRANCH_ADMIN, 401),
        (db.ROLE_HR, 501),
        (db.ROLE_OPS_DIRECTOR, 601),
        (db.ROLE_OWNER, 701),
        (db.ROLE_SUPERADMIN, ADMIN_ID),
    ]}
    assert has_permission(users[db.ROLE_WORKER], Permission.MANAGE_OWN_SALES_PLAN)
    assert not has_permission(users[db.ROLE_WORKER], Permission.POST_DAY_COMMENT)
    assert not has_permission(users[db.ROLE_MANAGER], Permission.CREATE_BRANCH_INVITE)
    assert has_permission(users[db.ROLE_MANAGER], Permission.MENTION_USERS)
    assert has_permission(users[db.ROLE_BRANCH_ADMIN], Permission.CREATE_BRANCH_INVITE)
    assert not has_permission(users[db.ROLE_BRANCH_ADMIN], Permission.EDIT_STAFFING_RATES)
    assert has_permission(users[db.ROLE_HR], Permission.EDIT_STAFFING_RATES)
    assert has_permission(users[db.ROLE_HR], Permission.VERIFY_TIMESHEET)
    assert not has_permission(users[db.ROLE_HR], Permission.VIEW_FOT_ANALYTICS)
    assert has_permission(users[db.ROLE_OPS_DIRECTOR], Permission.VIEW_FOT_ANALYTICS)
    assert not has_permission(users[db.ROLE_OPS_DIRECTOR], Permission.MANAGE_ROLES)
    assert has_permission(users[db.ROLE_OWNER], Permission.MANAGE_ROLES)
    assert has_permission(users[db.ROLE_SUPERADMIN], Permission.PAUSE_SYSTEM)

    # Изоляция филиала для branch_admin Абая -> Гагарина запрещена
    gagarina_id = env_db["gagarina"]["id"]
    with pytest.raises(PermissionDeniedError):
        require_permission(users[db.ROLE_BRANCH_ADMIN], Permission.VIEW_BRANCH_SCHEDULE, target_branch_id=gagarina_id)

    # Менеджер не может одобрить свою заявку
    ok, _ = can_decide_request(users[db.ROLE_MANAGER], 301, "Абая")
    assert ok is False


# ---------------------------------------------------------------------
# 4. Онбординг: 24ч ссылки, управляющий, граница 86400 сек
# ---------------------------------------------------------------------
def test_invite_links_24h_boundary_and_branch_admin_onboarding(env_db):
    owner = run(db.get_user(701))
    badmin = run(db.get_user(401))
    manager = run(db.get_user(301))
    base_ts = 1_700_000_000

    # Менеджер не может создавать ссылки приглашения
    with pytest.raises(PermissionDeniedError):
        run(create_invite_link(manager, db.ROLE_WORKER, env_db["abaya"]["id"], now_ts=base_ts))

    # Управляющий не может создать ссылку для чужого филиала или на роль HR
    with pytest.raises(PermissionDeniedError):
        run(create_invite_link(badmin, db.ROLE_WORKER, env_db["gagarina"]["id"], now_ts=base_ts))
    with pytest.raises(PermissionDeniedError):
        run(create_invite_link(badmin, db.ROLE_HR, env_db["abaya"]["id"], now_ts=base_ts))

    # Управляющий создаёт 24ч ссылку: в БД хранится только хэш
    inv = run(create_invite_link(badmin, db.ROLE_WORKER, now_ts=base_ts))
    with sqlite3.connect(db.DB_FILE) as con:
        stored_hash = con.execute("SELECT token_hash FROM invite_links WHERE id = ?", (inv["id"],)).fetchone()[0]
    assert stored_hash == hash_invite_token(inv["token"])
    assert inv["token"] != stored_hash

    # Ровно на границе 86400 сек ссылка уже просрочена
    with pytest.raises(InviteInvalidError):
        run(redeem_invite_token(inv["token"], 9901, "Опоздавший", "Бариста", now_ts=base_ts + INVITE_TTL_24H))

    # За 1 секунду до конца (86399 сек) ссылка ещё валидна
    reg = run(redeem_invite_token(inv["token"], 9902, "Успевший", "Бариста", now_ts=base_ts + INVITE_TTL_24H - 1))
    assert reg["branch_id"] == env_db["abaya"]["id"]
    assert reg["role"] == db.ROLE_WORKER

    # Владелец создаёт ссылку для нового Управляющего нового филиала
    adm_inv = run(create_invite_link(owner, db.ROLE_BRANCH_ADMIN, branch_id=None, max_uses=1, now_ts=base_ts))
    new_boss = run(
        redeem_invite_token(
            adm_inv["token"],
            9903,
            "Новый Босс",
            "Управляющий",
            new_branch_name="Алма-Ата Центр",
            new_branch_address="пр. Назарбаева 10",
            now_ts=base_ts + 100,
        )
    )
    assert new_boss["role"] == db.ROLE_BRANCH_ADMIN
    assert new_boss["branch"] == "Алма-Ата Центр"
    # Управляющий настраивает геопозицию своего нового филиала и 24ч ссылку
    updated = run(setup_branch_by_admin(new_boss, new_boss["branch_id"], lat=43.25, lon=76.95, now_ts=base_ts + 200))
    assert updated["id"] == new_boss["branch_id"]
    assert run(db.get_branch_point("Алма-Ата Центр"))["lat"] == 43.25


# ---------------------------------------------------------------------
# 5. Live Status, комментарии, @упоминания, штатка, автотабель, аналитика ФОТ
# ---------------------------------------------------------------------
def test_invite_does_not_overwrite_registered_user(env_db):
    """Приглашение не меняет роль, статус и филиал уже зарегистрированного; попытка не тратит ссылку."""
    badmin = run(db.get_user(401))
    base_ts = 1_700_000_000
    inv = run(create_invite_link(badmin, db.ROLE_WORKER, now_ts=base_ts))
    run(db.add_user(9911, "Уволенный Тест", "Абая", "Бариста", db.ROLE_WORKER, db.USER_INACTIVE))

    def uses():
        with sqlite3.connect(db.DB_FILE) as con:
            return con.execute("SELECT uses_count FROM invite_links WHERE id = ?", (inv["id"],)).fetchone()[0]

    before = dict(run(db.get_user(ADMIN_ID)))
    with pytest.raises(ConflictError):
        run(redeem_invite_token(inv["token"], ADMIN_ID, "Тестов Тест", "Бариста", now_ts=base_ts + 10))
    after = dict(run(db.get_user(ADMIN_ID)))
    assert after == before
    assert after["role"] == db.ROLE_SUPERADMIN
    assert uses() == 0

    with pytest.raises(ConflictError):
        run(redeem_invite_token(inv["token"], 9911, "Уволенный Тест", "Бариста", now_ts=base_ts + 20))
    assert run(db.get_user(9911))["status"] == db.USER_INACTIVE
    assert uses() == 0

    reg = run(redeem_invite_token(inv["token"], 9912, "Новичков Тест", "Бариста", now_ts=base_ts + 30))
    assert reg["role"] == db.ROLE_WORKER
    assert run(db.get_user(9912))["status"] == db.USER_ACTIVE
    assert uses() == 1


def test_live_status_worker_visibility_vs_manager(env_db):
    abaya_id = env_db["abaya"]["id"]
    today_s = FIXED_TODAY.isoformat()
    run(db.set_shift(201, today_s, "09:00 - 18:00"))
    run(db.set_shift(202, today_s, "09:00 - 18:00"))
    run(db.set_shift(203, today_s, "14:00 - 22:00"))
    run(db.set_shift(301, today_s, "09:00 - 18:00"))
    run(db.add_attendance(201, "Абая", int(at(8, 55).timestamp()), today_s, ""))
    run(db.add_attendance(301, "Абая", int(at(9, 0).timestamp()), today_s, ""))

    mgr = run(db.get_user(301))
    w1 = run(db.get_user(201))
    # Явно связываем коллегу 202 (а 203 — нет)
    run(add_colleague_link(mgr, 201, 202, abaya_id))

    live_mgr = run(get_live_status(mgr, abaya_id, at(9, 25)))
    assert live_mgr["counts"]["on_shift"] == 2
    assert live_mgr["counts"]["late"] == 1  # 202 опоздал на 25 мин
    late_emp = next(e for e in live_mgr["employees"] if e["user_id"] == 202)
    assert late_emp["late_minutes"] == 25

    live_w1 = run(get_live_status(w1, abaya_id, at(9, 25)))
    visible_ids = {e["user_id"] for e in live_w1["employees"]}
    assert 201 in visible_ids and 202 in visible_ids and 301 in visible_ids
    assert 203 not in visible_ids  # не связанный коллега в другой смене скрыт


def test_comments_and_mentions_permissions(env_db):
    abaya_id = env_db["abaya"]["id"]
    today_s = FIXED_TODAY.isoformat()
    run(db.set_shift(201, today_s, "09:00 - 18:00"))
    shift_id = run(get_live_status(run(db.get_user(301)), abaya_id, at(9, 0)))
    assert shift_id["branch_id"] == abaya_id

    with sqlite3.connect(db.DB_FILE) as con:
        sid = con.execute("SELECT id FROM schedules WHERE user_id = 201 AND date_str = ?", (today_s,)).fetchone()[0]

    w1 = run(db.get_user(201))
    w2 = run(db.get_user(202))
    mgr = run(db.get_user(301))

    # Работник может комментировать свою смену, но НЕ день и НЕ с @упоминаниями
    c1 = run(create_comment(w1, abaya_id, today_s, "Принесу стаканы", shift_id=sid))
    assert c1["shift_id"] == sid
    with pytest.raises(PermissionDeniedError):
        run(create_comment(w2, abaya_id, today_s, "Чужая смена", shift_id=sid))
    with pytest.raises(PermissionDeniedError):
        run(create_comment(w1, abaya_id, today_s, "На день", shift_id=None))
    with pytest.raises(PermissionDeniedError):
        run(create_comment(w1, abaya_id, today_s, "Пинг", shift_id=sid, mentioned_user_ids=[202]))

    # Менеджер комментирует день и упоминает сотрудников
    c2 = run(create_comment(mgr, abaya_id, today_s, "@201 @202 генеральная уборка", shift_id=None, mentioned_user_ids=[201, 202]))
    assert c2["mentioned_user_ids"] == [201, 202]
    items = run(list_comments(w1, abaya_id, today_s, today_s))
    assert len(items) == 2


def test_hr_timesheets_compensation_leaderboard_and_network_fot(env_db):
    abaya_id = env_db["abaya"]["id"]
    gagarina_id = env_db["gagarina"]["id"]
    hr = run(db.get_user(501))
    ops = run(db.get_user(601))
    mgr = run(db.get_user(301))
    w1 = run(db.get_user(201))
    w2 = run(db.get_user(202))
    month = "2026-10"

    # Назначаем ставки в штатке
    run(set_staffing_rate(hr, 201, "hourly", 2000, 250, "2026-10-01"))
    run(set_staffing_rate(hr, 202, "per_shift", 15000, 200, "2026-10-01"))
    run(set_staffing_rate(hr, 801, "hourly", 2000, 200, "2026-10-01"))

    # Смены и приходы: 201 пришёл вовремя 04.10 и опоздал на 30 мин 05.10
    d1 = "2026-10-04"
    d2 = "2026-10-05"
    run(db.set_shift(201, d1, "09:00 - 18:00"))
    run(db.set_shift(201, d2, "09:00 - 18:00"))
    run(db.set_shift(202, d1, "09:00 - 18:00"))
    run(db.set_shift(801, d1, "09:00 - 18:00"))
    run(db.add_attendance(201, "Абая", int(at(9, 0, datetime(2026, 10, 4).date()).timestamp()), d1, ""))
    run(db.add_attendance(201, "Абая", int(at(9, 30, datetime(2026, 10, 5).date()).timestamp()), d2, "опоздание 30 мин"))
    run(db.add_attendance(202, "Абая", int(at(9, 0, datetime(2026, 10, 4).date()).timestamp()), d1, ""))
    run(db.add_attendance(801, "Гагарина", int(at(9, 0, datetime(2026, 10, 4).date()).timestamp()), d1, ""))

    # Автотабель
    ts_rows = run(generate_timesheets(hr, abaya_id, d1, d2))
    run(generate_timesheets(hr, gagarina_id, d1, d2))
    by_key = {(r["user_id"], r["date_str"]): r for r in ts_rows}
    assert by_key[(201, d1)]["accrued_pay"] == 18_000
    assert by_key[(201, d2)]["late_minutes"] == 30
    assert by_key[(201, d2)]["accrued_pay"] == 17_000

    # Ручная правка + утверждение HR не затираются повторным автоформированием
    updated_ts = run(adjust_or_verify_timesheet(hr, by_key[(201, d2)]["id"], "verified", accrued_pay=17_500))
    assert updated_ts["status"] == "verified"
    ts_rows2 = run(generate_timesheets(hr, abaya_id, d1, d2))
    assert next(r for r in ts_rows2 if r["id"] == updated_ts["id"])["accrued_pay"] == 17_500

    # Планы продаж и расчёт бонуса/медианы работника
    run(set_sales_plan(w1, 201, month, target_amount=400_000))
    run(update_sales_actual(mgr, 201, month, actual_amount=420_000))
    run(set_sales_plan(w2, 202, month, target_amount=300_000))
    run(update_sales_actual(mgr, 202, month, actual_amount=150_000))

    comp = run(get_worker_compensation_overview(w1, 201, month))
    assert comp["expected_bonus"] == 10_000
    assert comp["current_bonus"] == 10_500
    assert comp["accrued_base_pay"] == 35_500  # 18_000 + 17_500
    assert comp["current_total_pay"] == 46_000
    assert comp["personal_monthly_median_pay"] == 46_000.0
    assert comp["branch_monthly_median_pay"] == 32_000.0  # median([46000, 18000])

    # Чек-лист и сухая недельная статистика (без игровых рангов и Топ-1 бонуса)
    run(seed_default_knowledge())
    chk = run(get_checklist_with_status(w1, abaya_id, d1))
    assert chk
    run(complete_checklist_item(w1, chk[0]["id"], d1))
    stats = run(get_weekly_branch_stats(w1, abaya_id, "2026-10-04"))
    assert "top_performer" not in stats and "leaderboard" not in stats and "median_score" not in stats
    emp_201 = next(e for e in stats["employees"] if e["user_id"] == 201)
    assert emp_201["planned_shifts"] == 2
    assert emp_201["attended_count"] == 2
    assert emp_201["on_time_count"] == 1
    assert emp_201["late_minutes"] == 30
    assert emp_201["checklist_completed"] == 1
    assert "rank" not in emp_201 and "bonus_amount" not in emp_201 and "is_top1_bonus" not in emp_201

    # Менеджер видит сухую статистику своей команды (без рангов)
    run(add_manager_team_link(mgr, 301, 201, abaya_id))
    team = run(get_manager_team_efficiency(mgr, 301, month))
    assert team["team_size"] == 1 and team["team_members"][0]["user_id"] == 201
    assert team["team_late_minutes"] == 30
    assert team["team_sales_total"] == 420_000
    assert "manager_rank" not in team and "branch_rank" not in team

    # Выручка филиалов: Абая d1 нормальная (250 000), d2 просела (20 000 при ФОТ 17 500 -> > 35%)
    run(record_branch_revenue(ops, abaya_id, d1, 250_000))
    run(record_branch_revenue(ops, abaya_id, d2, 20_000))
    run(record_branch_revenue(ops, gagarina_id, d1, 180_000))

    net = run(get_network_analytics(ops, d1, d2, month, fot_threshold_pct=35.0))
    assert net["plans_summary"]["plans_completed_count"] == 1
    assert "branch_leaderboard" not in net and len(net["branch_summaries"]) >= 2
    assert net["lateness_summary"]["late_count"] == 1
    assert net["lateness_summary"]["on_time_count"] == 3
    assert net["lateness_summary"]["late_employees"][0]["late_minutes"] == 30
    assert any(a["branch_id"] == abaya_id and a["date_str"] == d2 for a in net["irrational_fot_alerts"])


def test_waiters_have_no_bonuses_anywhere(env_db):
    abaya_id = env_db["abaya"]["id"]
    hr = run(db.get_user(501))
    ops = run(db.get_user(601))
    mgr = run(db.get_user(301))
    month = "2026-10"

    assert is_waiter_position("Официант")
    assert is_waiter_position("Старший официант")
    assert is_waiter_position("Даяршы")
    assert is_waiter_position("Waiter")
    assert not is_waiter_position("Бариста")

    run(db.add_user(901, "Тест Официант", "Абая", "Официант", db.ROLE_WORKER, db.USER_ACTIVE))
    waiter = run(db.get_user(901))

    # Нельзя назначить официанту процентный бонус или схему fixed_plus_bonus
    with pytest.raises(ValidationDomainError):
        run(set_staffing_rate(hr, 901, "hourly", 2000, 250, "2026-10-01"))
    with pytest.raises(ValidationDomainError):
        run(set_staffing_rate(hr, 901, "fixed_plus_bonus", 150000, 0, "2026-10-01"))

    # Обычная ставка без бонуса разрешена
    rate = run(set_staffing_rate(hr, 901, "hourly", 2000, 0, "2026-10-01"))
    assert rate["bonus_percent_bp"] == 0

    # Даже если в БД осталась старая запись с бонусом, при расчётах официант получает 0 бонуса
    async def _inject_legacy_bonus():
        async with db.open_db() as conn:
            await conn.execute("UPDATE staffing_rates SET bonus_percent_bp = 500 WHERE user_id = 901")
            await conn.commit()

    run(_inject_legacy_bonus())
    rates = run(get_staffing_rates(hr, user_id=901))
    assert rates[0]["bonus_percent_bp"] == 0

    run(set_sales_plan(waiter, 901, month, target_amount=400_000))
    run(update_sales_actual(mgr, 901, month, actual_amount=500_000))
    comp = run(get_worker_compensation_overview(waiter, 901, month))
    assert comp["bonus_percent_bp"] == 0
    assert comp["expected_bonus"] == 0
    assert comp["current_bonus"] == 0
    assert comp["current_total_pay"] == comp["accrued_base_pay"]

    net = run(get_network_analytics(ops, "2026-10-01", "2026-10-31", month))
    abaya_sum = next(b for b in net["branch_summaries"] if b["branch_id"] == abaya_id)
    assert abaya_sum["fot_bonuses"] == 0


def test_ai_hooks_and_knowledge_assistant(env_db):
    run(seed_default_knowledge())
    received = []

    async def on_event(evt: DomainEvent):
        received.append(evt.event_type)

    event_bus.subscribe("ChecklistCompleted", on_event)
    try:
        w1 = run(db.get_user(201))
        chk = run(get_checklist_with_status(w1, env_db["abaya"]["id"], FIXED_TODAY.isoformat()))
        run(complete_checklist_item(w1, chk[0]["id"], FIXED_TODAY.isoformat()))
        assert "ChecklistCompleted" in received
        assistant = DefaultKnowledgeAssistant()
        ans = run(assistant.answer_onboarding_question(201, env_db["abaya"]["id"], "история сети"))
        assert "История" in ans
        guide = run(assistant.guide_checklist_step(201, chk[0]["id"], {}))
        assert len(guide["steps"]) >= 1
    finally:
        event_bus.clear_subscribers()


def test_bot_live_invite_and_start_inv_integration(tg, env_db, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(B, "_bot_username", None)

    async def fake_get_me():
        return SimpleNamespace(username="test_smena_bot")

    monkeypatch.setattr(B.bot, "get_me", fake_get_me)

    # Управляющий создаёт 24ч инвайт через /invite
    inv_replies = tg.send(401, "/invite")
    text = tg.texts_to(inv_replies, 401)[0]
    assert "t.me/test_smena_bot?start=inv_" in text
    token = text.split("?start=inv_")[1].split()[0]

    # Новый сотрудник регистрируется через /start inv_<token>
    tg.send(9500, f"/start inv_{token}")
    tg.send(9500, "Приглашённый Пётр")
    reg_replies = tg.send(9500, "Бариста")
    assert "Вы зарегистрированы" in tg.texts_to(reg_replies, 9500)[0]
    assert run(db.get_user(9500))["branch"] == "Абая"

    # Команда /live показывает статус смены
    run(db.set_shift(9500, FIXED_TODAY.isoformat(), "09:00 - 18:00"))
    live_replies = tg.send(401, "/live")
    assert "Сейчас на смене" in tg.texts_to(live_replies, 401)[0]
