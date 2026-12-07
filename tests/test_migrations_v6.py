"""Тесты миграции схемы с SCHEMA_VERSION = 5 на SCHEMA_VERSION = 6 и бэкапов."""
import sqlite3
from datetime import date
from pathlib import Path

import db
from conftest import ADMIN_ID, run


def make_v5_db(path: Path):
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE users (
            telegram_id INTEGER PRIMARY KEY,
            full_name TEXT NOT NULL,
            branch TEXT NOT NULL,
            position TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'worker',
            status TEXT NOT NULL DEFAULT 'active'
        );
        CREATE TABLE schedules (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            date_str TEXT NOT NULL,
            shift_time TEXT NOT NULL
        );
        CREATE UNIQUE INDEX idx_schedules_user_date ON schedules(user_id, date_str);
        CREATE TABLE schedule_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            date_str TEXT NOT NULL,
            desired_time TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'PENDING'
        );
        CREATE TABLE system_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE attendance (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            branch TEXT NOT NULL,
            ts INTEGER NOT NULL,
            date_str TEXT NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            geo_m INTEGER,
            geo_acc INTEGER,
            geo_note TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE branch_points (
            branch TEXT PRIMARY KEY,
            lat REAL NOT NULL,
            lon REAL NOT NULL,
            updated_at INTEGER NOT NULL
        );
        CREATE TABLE user_devices (
            user_id INTEGER PRIMARY KEY,
            dev_hash TEXT NOT NULL,
            bound_at INTEGER NOT NULL
        );
        CREATE TABLE consents (
            user_id INTEGER NOT NULL,
            version TEXT NOT NULL,
            agreed_at INTEGER NOT NULL,
            PRIMARY KEY(user_id, version)
        );

        INSERT INTO users VALUES (111, 'Главный Админ', '—', 'Суперадмин', 'superadmin', 'active');
        INSERT INTO users VALUES (222, 'Иван Бариста', 'Абая', 'Бариста', 'worker', 'active');
        INSERT INTO users VALUES (333, 'Анна Касса', 'Гагарина', 'Кассир', 'manager', 'active');
        INSERT INTO users VALUES (444, 'Олег Старый', 'Достык', 'Бариста', 'worker', 'inactive');
        INSERT INTO schedules (user_id, date_str, shift_time) VALUES (222, '2026-12-01', '09:00 - 18:00');
        INSERT INTO schedule_requests (user_id, date_str, desired_time, status)
            VALUES (222, '2026-12-02', 'Выходной', 'PENDING');
        INSERT INTO attendance (user_id, branch, ts, date_str, note, geo_m, geo_acc, geo_note)
            VALUES (222, 'Абая', 1796101200, '2026-12-01', 'опоздание 5 мин', 18, 10, 'на месте');
        INSERT INTO branch_points VALUES ('Абая', 43.2389, 76.8897, 1796000000);
        INSERT INTO user_devices VALUES (222, 'abcd', 1796101200);
        INSERT INTO consents VALUES (222, '2026-12-01', 1796101000);
        INSERT INTO system_settings VALUES ('is_paused', '0');
        PRAGMA user_version = 5;
    """)
    con.commit()
    con.close()


def test_migration_v5_to_v6_preserves_all_data_and_creates_backup(tmp_path, monkeypatch):
    path = tmp_path / "v5.db"
    make_v5_db(path)
    monkeypatch.setattr(db, "DB_FILE", str(path))

    run(db.init_db(ADMIN_ID, today=date(2026, 12, 7)))

    backup = tmp_path / "v5.db.bak-20261207"
    assert backup.exists()
    bcon = sqlite3.connect(backup)
    try:
        assert bcon.execute("PRAGMA user_version").fetchone()[0] == 5
        assert bcon.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 4
    finally:
        bcon.close()

    con = sqlite3.connect(path)
    try:
        assert con.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION == 6
        assert con.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"

        # Старые данные сохранены полностью
        assert con.execute("SELECT full_name, status FROM users WHERE telegram_id = 444").fetchone() == (
            "Олег Старый",
            "inactive",
        )
        assert con.execute("SELECT shift_time FROM schedules WHERE user_id = 222").fetchone() == ("09:00 - 18:00",)
        assert con.execute("SELECT desired_time, status FROM schedule_requests WHERE user_id = 222").fetchone() == (
            "Выходной",
            "PENDING",
        )
        assert con.execute("SELECT geo_m, geo_note FROM attendance WHERE user_id = 222").fetchone() == (18, "на месте")
        assert con.execute("SELECT lat, lon FROM branch_points WHERE branch = 'Абая'").fetchone() == (43.2389, 76.8897)
        assert con.execute("SELECT dev_hash FROM user_devices WHERE user_id = 222").fetchone() == ("abcd",)
        assert con.execute("SELECT version FROM consents WHERE user_id = 222").fetchone() == ("2026-12-01",)

        # Динамические филиалы перенесены и привязаны
        branches = {r[0]: r[1] for r in con.execute("SELECT name, code FROM branches").fetchall()}
        assert branches["Гагарина"] == "gagarina"
        assert branches["Абая"] == "abaya"
        assert "Достык" in branches

        # У пользователей проставлен branch_id (кроме NO_BRANCH '—')
        admin_bid = con.execute("SELECT branch_id FROM users WHERE telegram_id = 111").fetchone()[0]
        ivan_bid = con.execute("SELECT branch_id FROM users WHERE telegram_id = 222").fetchone()[0]
        dostyk_bid = con.execute("SELECT branch_id FROM users WHERE telegram_id = 444").fetchone()[0]
        assert admin_bid is None
        assert ivan_bid == con.execute("SELECT id FROM branches WHERE name = 'Абая'").fetchone()[0]
        assert dostyk_bid == con.execute("SELECT id FROM branches WHERE name = 'Достык'").fetchone()[0]

        # Новые таблицы присутствуют
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
        expected_tables = {
            "branches", "invite_links", "comments", "comment_mentions",
            "colleague_links", "manager_team_links", "staffing_rates",
            "sales_plans", "branch_revenue_logs", "timesheets",
            "weekly_efficiency", "knowledge_items", "checklist_completions",
            "audit_events", "refresh_tokens",
        }
        assert expected_tables.issubset(tables)
    finally:
        con.close()

    # Повторный init_db идемпотентен и не делает лишний бэкап
    run(db.init_db(ADMIN_ID, today=date(2026, 12, 8)))
    assert sorted(p.name for p in tmp_path.iterdir()) == ["v5.db", "v5.db.bak-20261207"]


def test_dynamic_branch_crud_and_rename_sync(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_FILE", str(tmp_path / "dyn.db"))
    run(db.init_db(ADMIN_ID, today=date(2026, 12, 7)))

    bid = run(db.create_branch("Самал-2", address="ул. Самал 10", created_at=100))
    b = run(db.get_branch(bid))
    assert b["name"] == "Самал-2" and b["code"].startswith("samal2")
    run(db.add_user(555, "Тест Юзер", "Самал-2", "Бариста"))
    assert run(db.get_user(555))["branch_id"] == bid

    assert run(db.update_branch(bid, name="Самал-3", address="ул. Самал 12"))
    assert run(db.get_user(555))["branch"] == "Самал-3"
    assert run(db.get_branch_by_name("Самал-3"))["address"] == "ул. Самал 12"
