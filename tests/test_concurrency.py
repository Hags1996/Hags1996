"""Тесты конкурентности и защиты от состояний гонки (asyncio.gather)."""
import asyncio
from datetime import datetime

import db
import qr
from conftest import ADMIN_ID, FIXED_TODAY, run
from core import ConflictError, InviteInvalidError
from core.onboarding import INVITE_TTL_24H, create_invite_link, redeem_invite_token
from core.schedules import decide_shift_request, process_qr_checkin

SECRET = "concurrency-secret"


def test_concurrent_single_use_invite_redemption(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_FILE", str(tmp_path / "conc_invite.db"))
    run(db.init_db(ADMIN_ID, today=FIXED_TODAY))
    admin = run(db.get_user(ADMIN_ID))
    abaya = run(db.get_branch_by_name("Абая"))
    base_ts = 1_700_000_000
    inv = run(create_invite_link(admin, db.ROLE_WORKER, abaya["id"], max_uses=1, now_ts=base_ts))

    async def compete():
        tasks = [
            redeem_invite_token(inv["token"], 2000 + i, f"Юзер {i}", "Бариста", now_ts=base_ts + 10)
            for i in range(6)
        ]
        return await asyncio.gather(*tasks, return_exceptions=True)

    results = run(compete())
    successes = [r for r in results if isinstance(r, dict)]
    failures = [r for r in results if isinstance(r, InviteInvalidError)]
    assert len(successes) == 1
    assert len(failures) == 5


def test_concurrent_qr_checkin_with_auto_shift(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_FILE", str(tmp_path / "conc_qr.db"))
    run(db.init_db(ADMIN_ID, today=FIXED_TODAY))
    run(db.add_user(3001, "Гонка Работник", "Абая", "Бариста", db.ROLE_WORKER, db.USER_ACTIVE))
    ts = int(datetime(FIXED_TODAY.year, FIXED_TODAY.month, FIXED_TODAY.day, 8, 57, 0).timestamp())
    run(db.agree_consent(3001, "2026-12-01", ts - 60))
    payload = qr.make_payload(SECRET, "abaya", ts)

    async def compete():
        tasks = [
            process_qr_checkin(3001, SECRET, payload, "c1" * 32, ts, auto_assign_shift=True)
            for _ in range(5)
        ]
        return await asyncio.gather(*tasks, return_exceptions=True)

    results = run(compete())
    successes = [r for r in results if isinstance(r, dict)]
    conflicts = [r for r in results if isinstance(r, ConflictError)]
    assert len(successes) == 1
    assert len(conflicts) == 4
    assert len(run(db.get_attendance(3001, FIXED_TODAY.isoformat()))) == 1
    assert len(run(db.get_audit_events("AutoShiftAssigned"))) == 1


def test_concurrent_manager_request_decision(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_FILE", str(tmp_path / "conc_req.db"))
    run(db.init_db(ADMIN_ID, today=FIXED_TODAY))
    run(db.add_user(4001, "Работник", "Абая", "Бариста", db.ROLE_WORKER, db.USER_ACTIVE))
    run(db.add_user(4002, "Менеджер 1", "Абая", "Менеджер", db.ROLE_MANAGER, db.USER_ACTIVE))
    run(db.add_user(4003, "Менеджер 2", "Абая", "Менеджер", db.ROLE_MANAGER, db.USER_ACTIVE))
    req_id = run(db.create_request(4001, "2026-10-10", "09:00 - 18:00"))
    m1, m2 = run(db.get_user(4002)), run(db.get_user(4003))

    async def compete():
        return await asyncio.gather(
            decide_shift_request(m1, req_id, True),
            decide_shift_request(m2, req_id, False),
            return_exceptions=True,
        )

    results = run(compete())
    assert sum(isinstance(r, dict) for r in results) == 1
    assert sum(isinstance(r, ConflictError) for r in results) == 1


def test_24h_invite_exact_second_boundary(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_FILE", str(tmp_path / "boundary.db"))
    run(db.init_db(ADMIN_ID, today=FIXED_TODAY))
    badmin_id = 5001
    run(db.add_user(badmin_id, "Управ", "Абая", "Управляющий", db.ROLE_BRANCH_ADMIN, db.USER_ACTIVE))
    badmin = run(db.get_user(badmin_id))
    t0 = 1_700_000_000
    inv = run(create_invite_link(badmin, db.ROLE_WORKER, max_uses=2, now_ts=t0))

    # 86399 -> валидно
    u1 = run(redeem_invite_token(inv["token"], 5002, "В последний момент", "Бариста", now_ts=t0 + INVITE_TTL_24H - 1))
    assert u1["status"] == db.USER_ACTIVE
    # 86400 -> истекло
    try:
        run(redeem_invite_token(inv["token"], 5003, "Ровно 24ч", "Бариста", now_ts=t0 + INVITE_TTL_24H))
        assert False, "Expected InviteInvalidError at exact 86400s boundary"
    except InviteInvalidError:
        pass
