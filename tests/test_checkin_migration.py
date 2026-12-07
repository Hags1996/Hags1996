"""Миграция согласий и привязок, повторные и одновременные записи."""
import asyncio
import sqlite3
from datetime import date
from pathlib import Path

import db
from conftest import run


def test_migration_v4_to_v5():
    # Минимальная реальная v4: прежняя отметка должна сохраниться и в копии, и в базе.
    with sqlite3.connect(db.DB_FILE) as con:
        con.executescript("""
            CREATE TABLE attendance (
                id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
                branch TEXT NOT NULL, ts INTEGER NOT NULL, date_str TEXT NOT NULL,
                note TEXT NOT NULL DEFAULT '', geo_m INTEGER, geo_acc INTEGER,
                geo_note TEXT NOT NULL DEFAULT ''
            );
            INSERT INTO attendance (user_id, branch, ts, date_str, geo_m, geo_note)
                VALUES (222, 'Точка 1', 123, '2026-12-01', 10, 'ok');
            PRAGMA user_version = 4;
        """)
    run(db.init_db(0, today=date(2026, 12, 1)))
    with sqlite3.connect(db.DB_FILE) as con:
        assert con.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
        assert con.execute("SELECT ts, geo_m FROM attendance").fetchall() == [(123, 10)]
        assert [r[1] for r in con.execute("PRAGMA table_info(user_devices)")] == [
            "user_id", "dev_hash", "bound_at"]
        assert [r[1] for r in con.execute("PRAGMA table_info(consents)")] == [
            "user_id", "version", "agreed_at"]
    backups = list(Path(db.DB_FILE).parent.glob("*.bak-*"))
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as con:
        assert con.execute("PRAGMA user_version").fetchone()[0] == 4
        assert con.execute("SELECT ts, geo_m FROM attendance").fetchall() == [(123, 10)]
    run(db.init_db(0))
    assert len(list(Path(db.DB_FILE).parent.glob("*.bak-*"))) == 1


def test_device_binding_is_atomic_and_can_be_reset(tg):
    async def compete():
        return await asyncio.gather(db.bind_device(222, "a" * 64, 123),
                                    db.bind_device(222, "b" * 64, 124))
    assert sorted(run(compete())) == [False, True]
    original = run(db.get_device(222))
    assert run(db.bind_device(222, original["dev_hash"], 999))
    assert run(db.get_device(222))["bound_at"] == original["bound_at"]
    run(db.unbind_device(222))
    assert run(db.get_device(222))["dev_hash"] == ""
    assert run(db.bind_device(222, "c" * 64, 1000))
    assert run(db.get_device(222))["bound_at"] == 1000


def test_consent_preserves_first_agreement_and_versions(tg):
    assert not run(db.has_consent(222, "draft-1"))
    run(db.agree_consent(222, "draft-1", 123))
    run(db.agree_consent(222, "draft-1", 456))
    assert run(db.has_consent(222, "draft-1"))
    assert not run(db.has_consent(222, "draft-2"))
    assert not run(db.has_consent(223, "draft-1"))
    with sqlite3.connect(db.DB_FILE) as con:
        assert con.execute("SELECT agreed_at FROM consents").fetchall() == [(123,)]
