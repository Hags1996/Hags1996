"""Интеграционные тесты FastAPI REST API (авторизация, RBAC, 401/403/409/422, ETag, QR, аналитика)."""
from datetime import datetime
import hashlib
import hmac
import json
import sqlite3
import time
from urllib.parse import urlencode

from fastapi.testclient import TestClient
import pytest

import db
import qr
from api.app import create_app
from api.auth import compute_device_hash, issue_access_token
from conftest import ADMIN_ID, FIXED_TODAY

JWT_SECRET = "test-jwt-secret-key-not-for-prod"
QR_SECRET = "test-qr-secret-key-not-for-prod"
BOT_TOKEN = "123456:TEST"
DEV_A = "a1" * 32
DEV_B = "b2" * 32


def make_tg_init_data(user_id: int, bot_token: str = BOT_TOKEN, auth_date: int | None = None) -> str:
    ts = auth_date if auth_date is not None else int(time.time())
    fields = {
        "auth_date": str(ts),
        "user": json.dumps({"id": user_id, "first_name": "Test"}, separators=(",", ":")),
    }
    data_check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    sig = hmac.new(secret_key, data_check.encode(), hashlib.sha256).hexdigest()
    return urlencode({**fields, "hash": sig})


def auth_headers(user_id: int, role: str, device_tag: str = DEV_A) -> dict[str, str]:
    dh = compute_device_hash(device_tag)
    token = issue_access_token(user_id, role, dh)
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def api_client(tmp_path, monkeypatch):
    monkeypatch.setenv("API_JWT_SECRET", JWT_SECRET)
    monkeypatch.setenv("QR_SECRET_KEY", QR_SECRET)
    monkeypatch.setenv("BOT_TOKEN", BOT_TOKEN)
    monkeypatch.setenv("FIRST_SUPERADMIN_ID", str(ADMIN_ID))
    monkeypatch.setattr(db, "DB_FILE", str(tmp_path / "api_test.db"))
    app = create_app()
    with TestClient(app) as client:
        yield client


def test_health_and_unauthenticated_401(api_client):
    assert api_client.get("/health").json() == {"status": "ok"}
    assert api_client.get("/api/v1/branches").status_code == 401
    assert api_client.get("/api/v1/branches", headers={"Authorization": "Bearer invalid.jwt.token"}).status_code == 401


def test_invite_auth_refresh_rotation_device_binding_and_logout(api_client):
    admin_hdrs = auth_headers(ADMIN_ID, db.ROLE_SUPERADMIN)
    # Получаем ID филиала Абая
    branches = api_client.get("/api/v1/branches", headers=admin_hdrs).json()["branches"]
    abaya_id = next(b["id"] for b in branches if b["name"] == "Абая")

    # Создаём 24ч инвайт для управляющего и работника
    inv_resp = api_client.post(
        "/api/v1/invites",
        headers=admin_hdrs,
        json={"target_role": "worker", "branch_id": abaya_id, "ttl_seconds": 86400, "max_uses": 1},
    )
    assert inv_resp.status_code == 201
    token = inv_resp.json()["token"]

    # Регистрация работника через инвайт -> выдаются access/refresh + привязывается устройство
    reg = api_client.post(
        "/api/v1/auth/invite",
        json={
            "token": token,
            "init_data": make_tg_init_data(1001),
            "full_name": "Алибек Тест",
            "position": "Бариста",
            "device_tag": DEV_A,
        },
    )
    assert reg.status_code == 201
    body = reg.json()
    assert body["user"]["role"] == "worker"
    assert body["user"]["branch_id"] == abaya_id
    access = body["access_token"]
    refresh = body["refresh_token"]

    # С другим device_tag refresh отклонён (403)
    assert api_client.post("/api/v1/auth/refresh", json={"refresh_token": refresh, "device_tag": DEV_B}).status_code == 403

    # Нормальная ротация refresh
    ref2 = api_client.post("/api/v1/auth/refresh", json={"refresh_token": refresh, "device_tag": DEV_A})
    assert ref2.status_code == 200
    new_refresh = ref2.json()["refresh_token"]
    assert new_refresh != refresh

    # Повторное использование старого refresh-токена отклоняется (401)
    assert api_client.post("/api/v1/auth/refresh", json={"refresh_token": refresh, "device_tag": DEV_A}).status_code == 401

    # Повторный логин по Telegram initData с чужого телефона отклонён (403), со своего -> 200
    init_data = make_tg_init_data(1001)
    assert api_client.post("/api/v1/auth/telegram", json={"init_data": init_data, "device_tag": DEV_B}).status_code == 403
    assert api_client.post("/api/v1/auth/telegram", json={"init_data": init_data, "device_tag": DEV_A}).status_code == 200

    # Сброс привязки устройства суперадмином немедленно блокирует старый access-токен
    assert api_client.post("/api/v1/users/1001/unbind-device", headers=admin_hdrs).status_code == 200
    assert api_client.get("/api/v1/calendar/me", headers={"Authorization": f"Bearer {access}"}).status_code == 403

    # Завершение сессии logout отзывает refresh
    assert api_client.post("/api/v1/auth/logout", headers=admin_hdrs, json={"refresh_token": new_refresh}).status_code == 200


def test_validation_422_xss_sqli_negative_and_extra_fields(api_client):
    admin_hdrs = auth_headers(ADMIN_ID, db.ROLE_SUPERADMIN)
    branches = api_client.get("/api/v1/branches", headers=admin_hdrs).json()["branches"]
    abaya_id = next(b["id"] for b in branches if b["name"] == "Абая")

    # XSS в названии филиала
    assert api_client.post("/api/v1/branches", headers=admin_hdrs, json={"name": "<script>alert(1)</script>"}).status_code == 422
    # SQLi в тексте комментария
    assert api_client.post(
        f"/api/v1/branches/{abaya_id}/comments",
        headers=admin_hdrs,
        json={"target_date": "2026-10-04", "body": "ok'; DROP TABLE users;--"},
    ).status_code == 422
    # Отрицательная сумма и лишнее поле
    assert api_client.put(
        "/api/v1/analytics/me/sales-plan",
        headers=admin_hdrs,
        json={"period_month": "2026-10", "target_amount": -100},
    ).status_code == 422
    assert api_client.post(
        "/api/v1/branches",
        headers=admin_hdrs,
        json={"name": "Валидный", "unexpected": True},
    ).status_code == 422


def test_end_to_end_branch_rbac_qr_hr_analytics_and_etag(api_client):
    import asyncio

    admin_hdrs = auth_headers(ADMIN_ID, db.ROLE_SUPERADMIN)
    branches = api_client.get("/api/v1/branches", headers=admin_hdrs).json()["branches"]
    abaya_id = next(b["id"] for b in branches if b["name"] == "Абая")
    gagarina_id = next(b["id"] for b in branches if b["name"] == "Гагарина")

    # Наполняем пользователей всех ролей
    async def seed_users():
        for uid, name, br, pos, role in [
            (201, "Работник Абая", "Абая", "Бариста", db.ROLE_WORKER),
            (301, "Менеджер Абая", "Абая", "Менеджер", db.ROLE_MANAGER),
            (401, "Управ Абая", "Абая", "Управляющий", db.ROLE_BRANCH_ADMIN),
            (501, "HR Сети", db.NO_BRANCH, "HR", db.ROLE_HR),
            (601, "COO Сети", db.NO_BRANCH, "COO", db.ROLE_OPS_DIRECTOR),
            (801, "Работник Гагарина", "Гагарина", "Бариста", db.ROLE_WORKER),
        ]:
            await db.add_user(uid, name, br, pos, role, db.USER_ACTIVE)

    asyncio.run(seed_users())

    w_hdrs = auth_headers(201, db.ROLE_WORKER)
    mgr_hdrs = auth_headers(301, db.ROLE_MANAGER)
    boss_hdrs = auth_headers(401, db.ROLE_BRANCH_ADMIN)
    hr_hdrs = auth_headers(501, db.ROLE_HR)
    ops_hdrs = auth_headers(601, db.ROLE_OPS_DIRECTOR)
    foreign_w_hdrs = auth_headers(801, db.ROLE_WORKER)

    # Изоляция филиала: управ Абая не может менять точку Гагарина (403)
    assert api_client.put(f"/api/v1/branches/{gagarina_id}/point", headers=boss_hdrs, json={"lat": 43.2, "lon": 76.9}).status_code == 403
    assert api_client.put(f"/api/v1/branches/{abaya_id}/point", headers=boss_hdrs, json={"lat": 43.2389, "lon": 76.8897}).status_code == 200

    # Заявка и запрет решения собственной заявки (403), повторное решение (409)
    req_r = api_client.post("/api/v1/requests", headers=mgr_hdrs, json={"dates": ["2026-10-10"], "desired_time": "09:00 - 18:00"})
    assert req_r.status_code == 201
    req_id = req_r.json()["request_ids"][0]
    assert api_client.post(f"/api/v1/requests/{req_id}/decide", headers=mgr_hdrs, json={"approve": True}).status_code == 403
    assert api_client.post(f"/api/v1/requests/{req_id}/decide", headers=boss_hdrs, json={"approve": True}).status_code == 200
    assert api_client.post(f"/api/v1/requests/{req_id}/decide", headers=boss_hdrs, json={"approve": False}).status_code == 409

    # QR-отметка: сначала согласие, затем сканирование; координаты не пишутся в БД
    ts = int(datetime(2026, 10, 4, 8, 55, 0).timestamp())
    payload = qr.make_payload(QR_SECRET, "abaya", ts)
    assert api_client.post(
        "/api/v1/qr/checkin",
        headers=w_hdrs,
        json={"payload": payload, "device_tag": DEV_A, "ts": ts, "lat": 43.2389, "lon": 76.8897, "acc": 12},
    ).status_code == 403  # нет согласия

    assert api_client.post("/api/v1/consent", headers=w_hdrs, json={"version": "2026-12-01"}).status_code == 200
    # Работник чужого филиала не может отметиться в Абая
    assert api_client.post(
        "/api/v1/qr/checkin",
        headers=foreign_w_hdrs,
        json={"payload": payload, "device_tag": DEV_A, "ts": ts},
    ).status_code == 403

    chk = api_client.post(
        "/api/v1/qr/checkin",
        headers=w_hdrs,
        json={"payload": payload, "device_tag": DEV_A, "ts": ts, "lat": 43.2389123, "lon": 76.8897456, "acc": 10},
    )
    assert chk.status_code == 200
    chk_body = chk.json()
    assert chk_body["auto_assigned"] is True
    assert chk_body["geo_note"] == "на месте"
    # Повторный скан в тот же день -> 409
    assert api_client.post(
        "/api/v1/qr/checkin",
        headers=w_hdrs,
        json={"payload": payload, "device_tag": DEV_A, "ts": ts + 10},
    ).status_code == 409

    # В БД нет сырых координат работника
    con = sqlite3.connect(db.DB_FILE)
    try:
        dump = "\n".join(con.iterdump())
    finally:
        con.close()
    assert "43.2389123" not in dump and "76.8897456" not in dump

    # Комментарии: работник не может писать комментарий на день (403), менеджер может (201)
    assert api_client.post(
        f"/api/v1/branches/{abaya_id}/comments",
        headers=w_hdrs,
        json={"target_date": "2026-10-04", "body": "На день"},
    ).status_code == 403
    assert api_client.post(
        f"/api/v1/branches/{abaya_id}/comments",
        headers=mgr_hdrs,
        json={"target_date": "2026-10-04", "body": "@201 протри витрину", "mentioned_user_ids": [201]},
    ).status_code == 201

    # HR: ставка, генерация автотабеля и проверка
    assert api_client.put(
        "/api/v1/hr/staffing/201",
        headers=w_hdrs,
        json={"salary_type": "hourly", "base_rate": 2000, "bonus_percent_bp": 250, "effective_from": "2026-10-01"},
    ).status_code == 403
    assert api_client.put(
        "/api/v1/hr/staffing/201",
        headers=hr_hdrs,
        json={"salary_type": "hourly", "base_rate": 2000, "bonus_percent_bp": 250, "effective_from": "2026-10-01"},
    ).status_code == 200
    ts_res = api_client.post(
        "/api/v1/hr/timesheets/generate",
        headers=hr_hdrs,
        json={"branch_id": abaya_id, "date_from": "2026-10-04", "date_to": "2026-10-04"},
    )
    assert ts_res.status_code == 200 and len(ts_res.json()["timesheets"]) == 1

    # План продаж, компенсация работника, выручка и сеть ФОТ
    assert api_client.put(
        "/api/v1/analytics/me/sales-plan",
        headers=w_hdrs,
        json={"period_month": "2026-10", "target_amount": 400000},
    ).status_code == 200
    assert api_client.put(
        "/api/v1/analytics/sales-actual",
        headers=mgr_hdrs,
        json={"user_id": 201, "period_month": "2026-10", "actual_amount": 420000},
    ).status_code == 200
    comp = api_client.get("/api/v1/analytics/me/compensation?month=2026-10", headers=w_hdrs)
    assert comp.status_code == 200 and comp.json()["expected_bonus"] == 10000

    assert api_client.post(
        f"/api/v1/analytics/branches/{abaya_id}/revenue",
        headers=ops_hdrs,
        json={"date_str": "2026-10-04", "revenue_amount": 150000},
    ).status_code == 201
    # Работник и HR не видят сетевую аналитику ФОТ (403)
    assert api_client.get("/api/v1/analytics/network?date_from=2026-10-04&date_to=2026-10-04&month=2026-10", headers=w_hdrs).status_code == 403
    assert api_client.get("/api/v1/analytics/network?date_from=2026-10-04&date_to=2026-10-04&month=2026-10", headers=hr_hdrs).status_code == 403
    net = api_client.get("/api/v1/analytics/network?date_from=2026-10-04&date_to=2026-10-04&month=2026-10", headers=ops_hdrs)
    assert net.status_code == 200 and net.json()["network_totals"]["revenue_amount"] == 150000
    assert "branch_summaries" in net.json() and "branch_leaderboard" not in net.json()

    # Сухая недельная сводка филиала без игрового Топ-1
    weekly = api_client.get(f"/api/v1/analytics/branches/{abaya_id}/weekly-stats?week_start=2026-10-04", headers=w_hdrs)
    assert weekly.status_code == 200
    assert "employees" in weekly.json() and "top_performer" not in weekly.json()

    # ETag 304 Not Modified для мобильного кэширования
    etag = net.headers.get("etag")
    assert etag
    cached = api_client.get(
        "/api/v1/analytics/network?date_from=2026-10-04&date_to=2026-10-04&month=2026-10",
        headers={**ops_hdrs, "If-None-Match": etag},
    )
    assert cached.status_code == 304

    # База знаний, чек-листы, ассистент, live status и гибридный календарь
    kn = api_client.get("/api/v1/knowledge", headers=w_hdrs)
    assert kn.status_code == 200 and len(kn.json()["items"]) >= 5
    chk_list = api_client.get("/api/v1/checklists?date_str=2026-10-04", headers=w_hdrs).json()["items"]
    assert api_client.post(f"/api/v1/checklists/{chk_list[0]['id']}/complete", headers=w_hdrs, json={"date_str": "2026-10-04"}).status_code == 200
    assert api_client.post("/api/v1/assistant/ask", headers=w_hdrs, json={"question": "чек-лист открытия"}).status_code == 200
    assert api_client.get(f"/api/v1/branches/{abaya_id}/live?at_ts={ts + 60}", headers=w_hdrs).status_code == 200
    assert api_client.get("/api/v1/calendar/me", headers=w_hdrs).status_code == 200

    # Неактивный пользователь получает 403 на любом эндпоинте
    assert api_client.post("/api/v1/users/201/status", headers=boss_hdrs, json={"active": False}).status_code == 200
    assert api_client.get("/api/v1/calendar/me", headers=w_hdrs).status_code == 403


def test_invite_requires_signed_telegram_identity(api_client):
    """Регистрация по приглашению не верит голому user_id: нужен подписанный initData."""
    admin_hdrs = auth_headers(ADMIN_ID, db.ROLE_SUPERADMIN)
    branches = api_client.get("/api/v1/branches", headers=admin_hdrs).json()["branches"]
    abaya_id = next(b["id"] for b in branches if b["name"] == "Абая")
    token = api_client.post(
        "/api/v1/invites",
        headers=admin_hdrs,
        json={"target_role": "worker", "branch_id": abaya_id, "ttl_seconds": 86400, "max_uses": 1},
    ).json()["token"]
    base = {"token": token, "full_name": "Тестов Тест", "position": "Бариста", "device_tag": DEV_A}

    def uses():
        with sqlite3.connect(db.DB_FILE) as con:
            return con.execute("SELECT uses_count FROM invite_links").fetchone()[0]

    # Старый формат с голым user_id больше не принимается
    assert api_client.post("/api/v1/auth/invite", json={**base, "user_id": 2002}).status_code == 422
    # Подпись другим ключом (подделка) -> 401
    forged = make_tg_init_data(2002, bot_token="999:FAKE")
    assert api_client.post("/api/v1/auth/invite", json={**base, "init_data": forged}).status_code == 401
    # Просроченный initData -> 401
    old = make_tg_init_data(2002, auth_date=int(time.time()) - 2 * 86_400)
    assert api_client.post("/api/v1/auth/invite", json={**base, "init_data": old}).status_code == 401
    # Подменить user внутри подписанных данных нельзя -> 401
    tampered = make_tg_init_data(2002).replace("%22id%22%3A2002", "%22id%22%3A2003")
    assert tampered != make_tg_init_data(2002)
    assert api_client.post("/api/v1/auth/invite", json={**base, "init_data": tampered}).status_code == 401
    assert uses() == 0
    with sqlite3.connect(db.DB_FILE) as con:
        assert con.execute("SELECT COUNT(*) FROM users WHERE telegram_id IN (2002, 2003)").fetchone()[0] == 0

    # Настоящая подпись -> регистрируется именно тот, кто подписан
    ok = api_client.post("/api/v1/auth/invite", json={**base, "init_data": make_tg_init_data(2002)})
    assert ok.status_code == 201
    assert ok.json()["user"]["telegram_id"] == 2002
    with sqlite3.connect(db.DB_FILE) as con:
        assert con.execute("SELECT role FROM users WHERE telegram_id = 2002").fetchone()[0] == "worker"
    assert uses() == 1
