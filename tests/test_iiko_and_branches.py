"""Тесты порта iiko (деньги и время) и отказоустойчивого модуля филиалов core/branches.py."""
import pytest

import bot as B
import db
from conftest import ADMIN_ID, FIXED_TODAY, run
from core import ValidationDomainError
from core import branches as core_branches
from core.hr import set_staffing_rate
from core.iiko import (
    IikoClientPort,
    IikoRevenueRecord,
    IikoWorkShiftRecord,
    UnconfiguredIikoClient,
    load_iiko_config,
    sync_iiko_revenue,
    sync_iiko_work_shifts,
)


def test_iiko_config_and_unconfigured_client(monkeypatch):
    monkeypatch.delenv("IIKO_API_MODE", raising=False)
    monkeypatch.delenv("IIKO_BASE_URL", raising=False)
    monkeypatch.delenv("IIKO_API_KEY", raising=False)
    cfg = load_iiko_config()
    assert not cfg.is_configured

    client = UnconfiguredIikoClient()
    assert isinstance(client, IikoClientPort)
    with pytest.raises(ValidationDomainError):
        run(client.fetch_revenue("abaya", "2026-10-01", "2026-10-02"))
    with pytest.raises(ValidationDomainError):
        run(client.fetch_work_shifts("abaya", "2026-10-01", "2026-10-02"))

    monkeypatch.setenv("IIKO_API_MODE", "server")
    monkeypatch.setenv("IIKO_BASE_URL", "https://iiko.example.local/")
    monkeypatch.setenv("IIKO_API_KEY", "test-only-placeholder")
    cfg2 = load_iiko_config()
    assert cfg2.is_configured and cfg2.base_url == "https://iiko.example.local"


def test_iiko_sync_revenue_and_work_shifts_partial_isolation(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_FILE", str(tmp_path / "iiko.db"))
    run(db.init_db(ADMIN_ID, today=FIXED_TODAY))
    run(db.add_user(501, "Кадровик Тест", db.NO_BRANCH, "HR", db.ROLE_HR, db.USER_ACTIVE))
    run(db.add_user(201, "Тест Один", "Абая", "Бариста", db.ROLE_WORKER, db.USER_ACTIVE))
    hr = run(db.get_user(501))
    run(set_staffing_rate(hr, 201, "hourly", 2000, 0, "2026-10-01"))

    # Одна битая запись (неизвестный филиал / отрицательная сумма) не роняет остальные
    rev_res = run(
        sync_iiko_revenue(
            [
                IikoRevenueRecord(branch_key="abaya", date_str="2026-10-04", revenue_amount=250_000),
                IikoRevenueRecord(branch_key="unknown_branch", date_str="2026-10-04", revenue_amount=100_000),
                IikoRevenueRecord(branch_key="abaya", date_str="2026-10-04", revenue_amount=-5),
            ],
            now_ts=1791000000,
        )
    )
    assert rev_res.processed == 1
    assert rev_res.skipped == 2
    assert len(rev_res.errors) == 2

    # Синхронизация времени и расчёт начислений по ставке (540 мин * 2000 / 60 = 18 000)
    sh_res = run(
        sync_iiko_work_shifts(
            [
                IikoWorkShiftRecord(user_key=201, branch_key="Абая", date_str="2026-10-04", worked_minutes=540, late_minutes=10),
                IikoWorkShiftRecord(user_key=99999, branch_key="Абая", date_str="2026-10-04", worked_minutes=480),
            ],
            now_ts=1791000100,
        )
    )
    assert sh_res.processed == 1
    assert sh_res.skipped == 1

    async def _check_db():
        async with db.open_db() as conn:
            async with conn.execute("SELECT revenue_amount FROM branch_revenue_logs") as cur:
                revs = [r[0] for r in await cur.fetchall()]
            async with conn.execute("SELECT actual_minutes, late_minutes, accrued_pay, status FROM timesheets WHERE user_id = 201") as cur:
                ts = dict(await cur.fetchone())
            return revs, ts

    revs, ts = run(_check_db())
    assert revs == [250_000]
    assert ts == {"actual_minutes": 540, "late_minutes": 10, "accrued_pay": 18_000, "status": "auto"}

    # Утверждённый HR табель (verified) синхронизация iiko не перезаписывает
    async def _verify_ts():
        async with db.open_db() as conn:
            await conn.execute("UPDATE timesheets SET status = 'verified', accrued_pay = 19000 WHERE user_id = 201")
            await conn.commit()

    run(_verify_ts())
    sh_res2 = run(
        sync_iiko_work_shifts(
            [IikoWorkShiftRecord(user_key=201, branch_key="Абая", date_str="2026-10-04", worked_minutes=300)],
            now_ts=1791000200,
        )
    )
    assert sh_res2.processed == 0 and sh_res2.skipped == 1
    _, ts_after = run(_check_db())
    assert ts_after["accrued_pay"] == 19_000


def test_dynamic_branches_and_fallback_on_db_error(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_FILE", str(tmp_path / "dyn_br.db"))
    run(db.init_db(ADMIN_ID, today=FIXED_TODAY))
    run(db.create_branch("Достык", code="dostyk"))

    # Бот видит новый филиал из БД без правки BRANCHES
    names = run(B._active_branches())
    assert "Достык" in names
    assert run(B._is_known_branch("Достык"))
    assert run(B._branch_code("Достык")) == "dostyk"
    assert run(B.resolve_branch("dostyk")) == "Достык"

    # При сбое БД бот не падает и откатывается на запасной список BRANCHES
    async def broken_list(*args, **kwargs):
        raise RuntimeError("db unavailable")

    monkeypatch.setattr(db, "list_branches", broken_list)
    fallback_names = run(core_branches.get_branch_names(B.BRANCHES, B._DEFAULT_BRANCHES))
    assert fallback_names == list(B.BRANCHES)
