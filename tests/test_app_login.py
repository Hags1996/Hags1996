"""Вход в мобильное приложение через бота: ядро, бот, API, гонки, граница срока."""
import asyncio
import sqlite3

from fastapi.testclient import TestClient
import pytest

import db
from api.app import create_app
from api.auth import compute_device_hash
from conftest import ADMIN_ID, register, run
from core import app_login

DEV_A = "a1" * 32
DEV_B = "b2" * 32
T0 = 1_700_000_000


def settings_rows():
    with sqlite3.connect(db.DB_FILE) as con:
        return con.execute("SELECT key, value FROM system_settings WHERE key LIKE 'applogin:%'").fetchall()


@pytest.fixture(autouse=True)
def _test_secrets(monkeypatch):
    """Хэш устройства считается с ключом сервера — в тестах выдуманные ключи."""
    monkeypatch.setenv("API_JWT_SECRET", "test-jwt-secret-key-not-for-prod")
    monkeypatch.setenv("QR_SECRET_KEY", "test-qr-secret-key-not-for-prod")


@pytest.fixture
def core_db():
    run(db.init_db(ADMIN_ID))


# ---------------------------------------------------------------------
# Ядро core/app_login.py
# ---------------------------------------------------------------------
def test_full_flow_is_one_time_and_stores_only_hash(core_db):
    dh = compute_device_hash(DEV_A)
    code = run(app_login.start_login(dh, now_ts=T0))
    assert app_login.is_valid_code(code)
    rows = settings_rows()
    assert len(rows) == 1
    assert code not in rows[0][0] and code not in rows[0][1]  # сырой код в базе не хранится

    assert run(app_login.poll_login(code, dh, now_ts=T0 + 1)) == (app_login.PENDING, None)
    assert run(app_login.confirm_login(code, ADMIN_ID, now_ts=T0 + 2)) == app_login.OK
    assert run(app_login.poll_login(code, dh, now_ts=T0 + 3)) == (app_login.OK, ADMIN_ID)
    # Код одноразовый
    assert run(app_login.poll_login(code, dh, now_ts=T0 + 4)) == (app_login.GONE, None)
    assert settings_rows() == []


def test_expiry_boundary_exactly_ttl(core_db):
    dh = compute_device_hash(DEV_A)
    code = run(app_login.start_login(dh, now_ts=T0))
    # За секунду до конца ещё работает, ровно на границе — уже нет
    assert run(app_login.confirm_login(code, ADMIN_ID, now_ts=T0 + app_login.TTL_SECONDS - 1)) == app_login.OK
    assert run(app_login.poll_login(code, dh, now_ts=T0 + app_login.TTL_SECONDS)) == (app_login.GONE, None)

    code2 = run(app_login.start_login(dh, now_ts=T0))
    assert run(app_login.confirm_login(code2, ADMIN_ID, now_ts=T0 + app_login.TTL_SECONDS)) == app_login.EXPIRED


def test_other_device_cannot_poll_and_second_person_cannot_take(core_db):
    dh_a, dh_b = compute_device_hash(DEV_A), compute_device_hash(DEV_B)
    code = run(app_login.start_login(dh_a, now_ts=T0))
    assert run(app_login.confirm_login(code, 1001, now_ts=T0 + 1)) == app_login.OK
    assert run(app_login.confirm_login(code, 1002, now_ts=T0 + 2)) == app_login.TAKEN
    # Чужой телефон с тем же кодом ничего не получает и код не сжигает
    assert run(app_login.poll_login(code, dh_b, now_ts=T0 + 3)) == (app_login.GONE, None)
    assert run(app_login.poll_login(code, dh_a, now_ts=T0 + 4)) == (app_login.OK, 1001)


def test_cancel_and_garbage_codes(core_db):
    dh = compute_device_hash(DEV_A)
    code = run(app_login.start_login(dh, now_ts=T0))
    run(app_login.cancel_login(code))
    assert run(app_login.poll_login(code, dh, now_ts=T0 + 1)) == (app_login.GONE, None)
    assert run(app_login.confirm_login(code, ADMIN_ID, now_ts=T0 + 1)) == app_login.EXPIRED
    for bad in ["", "x", "'; DROP TABLE users; --", "<script>alert(1)</script>", "a" * 33]:
        assert run(app_login.confirm_login(bad, ADMIN_ID, now_ts=T0)) == app_login.EXPIRED
        assert run(app_login.poll_login(bad, dh, now_ts=T0)) == (app_login.GONE, None)


def test_expired_codes_are_cleaned_and_pending_is_capped(core_db, monkeypatch):
    dh = compute_device_hash(DEV_A)
    run(app_login.start_login(dh, now_ts=T0))
    run(app_login.start_login(dh, now_ts=T0 + app_login.TTL_SECONDS + 1))
    assert len(settings_rows()) == 1  # старый истёкший удалён

    monkeypatch.setattr(app_login, "MAX_PENDING", 2)
    t = T0 + app_login.TTL_SECONDS + 2
    assert run(app_login.start_login(dh, now_ts=t)) is not None
    assert run(app_login.start_login(dh, now_ts=t)) is None


def test_concurrent_confirm_and_poll_exactly_one_wins(core_db):
    dh = compute_device_hash(DEV_A)
    code = run(app_login.start_login(dh, now_ts=T0))

    async def confirm_race():
        return await asyncio.gather(*(app_login.confirm_login(code, uid, now_ts=T0 + 1) for uid in (1001, 1002, 1003)))

    results = run(confirm_race())
    assert sorted(results) == [app_login.OK, app_login.TAKEN, app_login.TAKEN]

    async def poll_race():
        return await asyncio.gather(*(app_login.poll_login(code, dh, now_ts=T0 + 2) for _ in range(5)))

    polls = run(poll_race())
    assert sum(1 for r, _ in polls if r == app_login.OK) == 1
    assert sum(1 for r, _ in polls if r == app_login.GONE) == 4


# ---------------------------------------------------------------------
# Бот
# ---------------------------------------------------------------------
def test_bot_confirm_flow(tg):
    register(tg, 1001, name="Тестов Тест")
    dh = compute_device_hash(DEV_A)
    code = run(app_login.start_login(dh))

    replies = tg.send(1001, f"/start {app_login.START_PREFIX}{code}")
    ask = [r for r in replies if r["method"] == "sendMessage"]
    assert "Вход в приложение" in ask[-1]["text"]
    assert f"alog_ok:{code}" in ask[-1]["reply_markup"] and f"alog_no:{code}" in ask[-1]["reply_markup"]

    replies = tg.press(1001, f"alog_ok:{code}")
    assert any("Вход подтверждён" in t for t in tg.texts_to(replies, 1001))
    assert run(app_login.poll_login(code, dh)) == (app_login.OK, 1001)


def test_bot_cancel_unregistered_and_bad_link(tg):
    dh = compute_device_hash(DEV_A)
    code = run(app_login.start_login(dh))

    # Незарегистрированному — отказ без кнопок, код не подтверждён
    replies = tg.send(5555, f"/start {app_login.START_PREFIX}{code}")
    msgs = [r for r in replies if r["method"] == "sendMessage"]
    assert "только зарегистрированный сотрудник" in msgs[-1]["text"]
    assert not msgs[-1]["reply_markup"]
    tg.press(5555, f"alog_ok:{code}")
    assert run(app_login.poll_login(code, dh)) == (app_login.PENDING, None)

    # Битая ссылка
    replies = tg.send(ADMIN_ID, f"/start {app_login.START_PREFIX}<b>bad</b>")
    assert any("Ссылка входа неверная" in t for t in tg.texts_to(replies, ADMIN_ID))

    # «Это не я» — код больше не работает
    replies = tg.press(ADMIN_ID, f"alog_no:{code}")
    assert any("отменён" in t for t in tg.texts_to(replies, ADMIN_ID))
    assert run(app_login.poll_login(code, dh)) == (app_login.GONE, None)


# ---------------------------------------------------------------------
# API
# ---------------------------------------------------------------------
@pytest.fixture
def api_client(tmp_path, monkeypatch):
    monkeypatch.setenv("API_JWT_SECRET", "test-jwt-secret-key-not-for-prod")
    monkeypatch.setenv("QR_SECRET_KEY", "test-qr-secret-key-not-for-prod")
    monkeypatch.setenv("BOT_TOKEN", "123456:TEST")
    monkeypatch.setenv("FIRST_SUPERADMIN_ID", str(ADMIN_ID))
    monkeypatch.delenv("BOT_USERNAME", raising=False)
    monkeypatch.setattr(db, "DB_FILE", str(tmp_path / "api_login.db"))
    with TestClient(create_app()) as client:
        yield client


def test_api_login_flow(api_client, monkeypatch):
    run(db.add_user(1001, "Тестов Тест", "Абая", "Бариста", db.ROLE_WORKER, db.USER_ACTIVE))

    start = api_client.post("/api/v1/auth/login/start", json={"device_tag": DEV_A})
    assert start.status_code == 201
    body = start.json()
    code = body["code"]
    assert body["start_param"] == app_login.START_PREFIX + code
    assert body["link"] is None
    assert body["expires_in"] == app_login.TTL_SECONDS

    poll = {"code": code, "device_tag": DEV_A}
    assert api_client.post("/api/v1/auth/login/poll", json=poll).status_code == 202

    # Бот подтвердил вход пользователя 1001
    assert run(app_login.confirm_login(code, 1001)) == app_login.OK
    # Чужой телефон с тем же кодом — 410
    assert api_client.post("/api/v1/auth/login/poll", json={**poll, "device_tag": DEV_B}).status_code == 410
    ok = api_client.post("/api/v1/auth/login/poll", json=poll)
    assert ok.status_code == 200
    assert ok.json()["user"]["telegram_id"] == 1001
    assert ok.json()["access_token"] and ok.json()["refresh_token"]
    # Повторно тот же код не работает
    assert api_client.post("/api/v1/auth/login/poll", json=poll).status_code == 410

    monkeypatch.setenv("BOT_USERNAME", "@test_smena_bot")
    link = api_client.post("/api/v1/auth/login/start", json={"device_tag": DEV_A}).json()["link"]
    assert link.startswith("https://t.me/test_smena_bot?start=login_")


def test_api_login_rejects_inactive_bound_elsewhere_and_bad_input(api_client):
    run(db.add_user(1002, "Уволенный Тест", "Абая", "Бариста", db.ROLE_WORKER, db.USER_INACTIVE))
    run(db.add_user(1003, "Привязанный Тест", "Абая", "Бариста", db.ROLE_WORKER, db.USER_ACTIVE))
    run(db.bind_device(1003, compute_device_hash(DEV_B), T0))

    def start_and_confirm(uid):
        code = api_client.post("/api/v1/auth/login/start", json={"device_tag": DEV_A}).json()["code"]
        assert run(app_login.confirm_login(code, uid)) == app_login.OK
        return code

    # Неактивный — 403
    code = start_and_confirm(1002)
    assert api_client.post("/api/v1/auth/login/poll", json={"code": code, "device_tag": DEV_A}).status_code == 403
    # Аккаунт уже привязан к другому телефону — 403
    code = start_and_confirm(1003)
    assert api_client.post("/api/v1/auth/login/poll", json={"code": code, "device_tag": DEV_A}).status_code == 403

    # Неизвестный код — 410; мусор и лишние поля — 422
    assert api_client.post("/api/v1/auth/login/poll", json={"code": "A" * 32, "device_tag": DEV_A}).status_code == 410
    for bad in [
        {"code": "' OR 1=1 --", "device_tag": DEV_A},
        {"code": "A" * 32, "device_tag": "not-hex"},
        {"code": "A" * 32, "device_tag": DEV_A, "user_id": 1001},
    ]:
        assert api_client.post("/api/v1/auth/login/poll", json=bad).status_code == 422
    assert api_client.post("/api/v1/auth/login/start", json={"device_tag": "zz"}).status_code == 422
