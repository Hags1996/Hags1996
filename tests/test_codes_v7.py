"""Тесты 6-символьных кодов филиалов, персональных кодов сотрудников и миграции v6 -> v7."""
import hashlib
import hmac
import json
import re
import sqlite3
import time
from datetime import date, datetime
from pathlib import Path
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient

import db
from api.app import create_app
from api.auth import compute_device_hash, issue_access_token
from conftest import ADMIN_ID, FIXED_TODAY, run
from core.onboarding import create_invite_link, redeem_invite_token


def test_transliteration_and_code_format():
    # Русские, казахские и английские буквы сводятся к 1 латинской букве без дефисов и пробелов
    assert db.extract_initials("Тест Один Второй") == "TOV"
    assert db.extract_initials("Шыңғыс Әбдірахманов Қанатұлы") == "SAK"
    assert db.extract_initials("Жандос Чингиз-Юлия") == "ZCU"
    assert db.extract_initials("John Smith") == "JS"
    assert db.to_single_latin_letter("Официант") == "O"
    assert db.to_single_latin_letter("Даяршы") == "D"
    assert db.to_single_latin_letter("Шеф-повар") == "S"
    assert db.to_single_latin_letter("Қасса") == "K"
    assert db.to_single_latin_letter("Waiter") == "W"
    assert db.to_single_latin_letter("123") == "X"

    # 6-символьный код филиала: нормализация и уникальность при коллизиях
    assert db.normalize_branch_code(" alma01 ") == "ALMA01"
    with pytest.raises(ValueError):
        db.normalize_branch_code("SHORT")
    with pytest.raises(ValueError):
        db.normalize_branch_code("ALMA-1")

    used: set[str] = set()
    c1 = db.generate_branch_code("Абая", used)
    used.add(c1)
    c2 = db.generate_branch_code("Абая", used)
    used.add(c2)
    c3 = db.generate_branch_code("Самал-2", used)
    assert c1 == "ABAY00"
    assert c2 == "ABAY01"
    assert c3 == "SAMAL2"
    for code in (c1, c2, c3):
        assert db.BRANCH_CODE_RE.fullmatch(code)

    # Формат кода сотрудника: ГГГГММДД + инициалы + 6-симв код филиала + 1 буква должности + 3 случайных
    ts = int(datetime(2026, 12, 28, 10, 0).timestamp())
    emp = db.generate_employee_code(ts, "Тест Один Второй", "ALMA01", "Официант")
    assert emp.startswith("20261228TOVALMA01O")
    assert len(emp) == 8 + 3 + 6 + 1 + 3
    assert re.fullmatch(r"^[A-Z0-9]+$", emp)
    assert "-" not in emp and " " not in emp


def test_employee_code_assigned_once_and_immutable_on_transfer(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_FILE", str(tmp_path / "emp.db"))
    run(db.init_db(ADMIN_ID, today=FIXED_TODAY))

    admin = run(db.get_user(ADMIN_ID))
    assert admin["employee_code"]
    assert db.NO_BRANCH_CODE in admin["employee_code"]

    abaya = run(db.get_branch_by_name("Абая"))
    assert db.BRANCH_CODE_RE.fullmatch(abaya["branch_code"])
    assert abaya["code"] == "abaya"  # старый slug не тронут

    ts = int(datetime(2026, 12, 28, 11, 0).timestamp())
    code1 = run(db.add_user(201, "Тест Один", "Абая", "Официант", created_at=ts))
    assert code1.startswith(f"20261228TO{abaya['branch_code']}O")
    found = run(db.get_user_by_employee_code(code1.lower()))
    assert found and found["telegram_id"] == 201

    # Перевод в другой филиал и повторный add_user не меняют первоначальный код сотрудника
    run(db.set_user_branch(201, "Гагарина"))
    code2 = run(db.add_user(201, "Тест Один", "Гагарина", "Менеджер"))
    assert code2 == code1
    assert run(db.get_user(201))["employee_code"] == code1


def test_migration_v6_to_v7_preserves_old_codes_and_backfills(tmp_path, monkeypatch):
    path = tmp_path / "v6.db"
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE users (
            telegram_id INTEGER PRIMARY KEY,
            full_name TEXT NOT NULL,
            branch TEXT NOT NULL,
            position TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'worker',
            status TEXT NOT NULL DEFAULT 'active',
            branch_id INTEGER,
            created_at INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE schedules (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            date_str TEXT NOT NULL,
            shift_time TEXT NOT NULL
        );
        CREATE TABLE schedule_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            date_str TEXT NOT NULL,
            desired_time TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'PENDING'
        );
        CREATE TABLE system_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE branches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            code TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL UNIQUE,
            address TEXT NOT NULL DEFAULT '',
            info_json TEXT NOT NULL DEFAULT '{}',
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at INTEGER NOT NULL DEFAULT 0
        );
        INSERT INTO branches (id, code, name, is_active, created_at) VALUES (1, 'gagarina', 'Гагарина', 1, 0);
        INSERT INTO branches (id, code, name, is_active, created_at) VALUES (2, 'abaya', 'Абая', 1, 0);
        INSERT INTO users (telegram_id, full_name, branch, position, role, status, branch_id, created_at)
            VALUES (111, 'Главный Админ', '—', 'Суперадмин', 'superadmin', 'active', NULL, 1796600000);
        INSERT INTO users (telegram_id, full_name, branch, position, role, status, branch_id, created_at)
            VALUES (222, 'Тест Один', 'Абая', 'Официант', 'worker', 'active', 2, 1796600000);
        PRAGMA user_version = 6;
    """)
    con.commit()
    con.close()

    monkeypatch.setattr(db, "DB_FILE", str(path))
    run(db.init_db(111, today=date(2026, 12, 28)))

    assert (tmp_path / "v6.db.bak-20261228").exists()
    con = sqlite3.connect(path)
    try:
        assert con.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION == 7
        b_rows = dict(con.execute("SELECT code, branch_code FROM branches").fetchall())
        assert set(b_rows.keys()) == {"gagarina", "abaya"}  # старые slug-коды не изменились
        assert all(db.BRANCH_CODE_RE.fullmatch(v) for v in b_rows.values())

        u_rows = dict(con.execute("SELECT telegram_id, employee_code FROM users").fetchall())
        assert db.NO_BRANCH_CODE in u_rows[111]
        assert b_rows["abaya"] in u_rows[222]
        assert re.fullmatch(r"^[0-9]{8}TO" + b_rows["abaya"] + r"O[A-Z0-9]{3}$", u_rows[222])
    finally:
        con.close()


def test_invite_onboarding_and_api_branch_and_employee_codes(tmp_path, monkeypatch):
    bot_token = "123456:TEST-TOKEN-CODES"
    monkeypatch.setenv("API_JWT_SECRET", "jwt-secret-for-codes-test-0123456789")
    monkeypatch.setenv("QR_SECRET_KEY", "qr-secret-for-codes-test-0123456789")
    monkeypatch.setenv("BOT_TOKEN", bot_token)
    monkeypatch.setenv("FIRST_SUPERADMIN_ID", str(ADMIN_ID))
    monkeypatch.setattr(db, "DB_FILE", str(tmp_path / "api_codes.db"))

    app = create_app()
    with TestClient(app) as client:
        dev_tag = "a" * 64
        admin_hdrs = {
            "Authorization": f"Bearer {issue_access_token(ADMIN_ID, db.ROLE_SUPERADMIN, compute_device_hash(dev_tag))}"
        }

        # Создание филиала с явным 6-символьным branch_code
        r_ok = client.post(
            "/api/v1/branches",
            headers=admin_hdrs,
            json={"name": "Достык", "address": "ул. Тест 1", "branch_code": "dstk01"},
        )
        assert r_ok.status_code == 201
        branch_data = r_ok.json()
        assert branch_data["branch_code"] == "DSTK01"
        assert branch_data["code"] == "dostyk"

        # Дубль 6-символьного кода -> 409; неверная длина -> 422
        r_dup = client.post(
            "/api/v1/branches",
            headers=admin_hdrs,
            json={"name": "Достык 2", "branch_code": "DSTK01"},
        )
        assert r_dup.status_code == 409
        r_bad = client.post(
            "/api/v1/branches",
            headers=admin_hdrs,
            json={"name": "Достык 3", "branch_code": "BAD"},
        )
        assert r_bad.status_code == 422

        # Регистрация по инвайту выдаёт employee_code с DSTK01 в ответе UserDto
        inv = client.post(
            "/api/v1/invites",
            headers=admin_hdrs,
            json={"target_role": "worker", "branch_id": branch_data["id"], "ttl_seconds": 86400, "max_uses": 1},
        )
        assert inv.status_code == 201

        fields = {
            "auth_date": str(int(time.time())),
            "user": json.dumps({"id": 777, "first_name": "Test"}, separators=(",", ":")),
        }
        dcs = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
        sig = hmac.new(
            hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest(),
            dcs.encode(),
            hashlib.sha256,
        ).hexdigest()
        init_data = urlencode({**fields, "hash": sig})

        reg = client.post(
            "/api/v1/auth/invite",
            json={
                "token": inv.json()["token"],
                "init_data": init_data,
                "full_name": "Тест Два",
                "position": "Официант",
                "device_tag": "b" * 64,
            },
        )
        assert reg.status_code == 201
        emp_code = reg.json()["user"]["employee_code"]
        assert re.fullmatch(r"^[0-9]{8}TDDSTK01O[A-Z0-9]{3}$", emp_code)

        # Регистрация branch_admin с созданием нового филиала тоже генерирует оба кода
        admin_row = run(db.get_user(ADMIN_ID))
        inv2 = run(create_invite_link(admin_row, db.ROLE_BRANCH_ADMIN, branch_id=None, max_uses=1))
        ts_now = int(datetime(2026, 12, 28, 12, 0).timestamp())
        u_ba = run(
            redeem_invite_token(
                inv2["token"],
                778,
                "Тест Три",
                "Управляющий",
                new_branch_name="Мега-1",
                now_ts=ts_now,
            )
        )
        mega = run(db.get_branch_by_name("Мега-1"))
        assert mega["branch_code"] == "MEGA10"
        assert u_ba["employee_code"].startswith("20261228TTMEGA10U")
