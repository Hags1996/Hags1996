"""Проверка места при отметке, основа: расстояние (гаверсинус), оценка «на месте / под вопросом»,
запись расстояния к отметке, точка филиала /setpoint, миграция 4.
Все данные выдуманные: имена тестовые, координаты — произвольная точка."""
import json
import logging
import sqlite3
from datetime import date

import pytest

import bot as B
import db
import geo
from conftest import ADMIN_ID, register, run

WORKER, MANAGER, BOSS, BOSS2 = 900000011, 900000013, 900000014, 900000015
# Выдуманная точка филиала и шаг «метр к северу» (1° широты ≈ 111 195 м)
P_LAT, P_LON = 10.5, 20.25
M = 1 / 111_195
TS = 1_791_100_000   # выдуманное время сообщения


def north(meters):
    """Координаты в meters метрах к северу от точки филиала."""
    return P_LAT + meters * M, P_LON


def send_location(tg, user_id, lat, lon, ts=TS, acc=None, venue=False):
    """Пользователь присылает геопозицию сообщением."""
    loc = {"latitude": lat, "longitude": lon}
    if acc is not None:
        loc["horizontal_accuracy"] = acc
    uid = tg._next_id()
    msg = {"message_id": uid, "date": ts, "location": loc,
           "chat": {"id": user_id, "type": "private"},
           "from": {"id": user_id, "is_bot": False, "first_name": "Test"}}
    if venue:
        msg["venue"] = {"location": loc, "title": "Тест-кафе", "address": "Тестовая, 1"}
    return tg._run({"update_id": uid, "message": msg})


# --- чистые функции ---

def test_distance_haversine():
    assert geo.distance_m(P_LAT, P_LON, P_LAT, P_LON) == 0
    assert geo.distance_m(0, 0, 1, 0) == pytest.approx(111_195, abs=1)        # 1° по меридиану
    assert geo.distance_m(0, 0, 0, 90) == pytest.approx(10_007_543, abs=1)    # четверть экватора
    assert geo.distance_m(0, 0, 0, 180) == pytest.approx(20_015_087, abs=1)   # противоположная точка
    assert geo.distance_m(*north(230), P_LAT, P_LON) == pytest.approx(230, abs=0.5)
    assert geo.distance_m(60, 0, 60, 1) == pytest.approx(55_597, rel=0.001)   # на 60° градус долготы вдвое короче
    assert geo.distance_m(1, 2, 3, 4) == geo.distance_m(3, 4, 1, 2)


@pytest.mark.parametrize("dist, acc, ok", [
    (50, None, True), (50.4, 0, False), (51, None, False),     # на месте: ≤ 50 м
    (80, 40, True), (91, 40, False),                           # погрешность добавляется к 50 м
    (150, 100, True), (150, 5000, True), (151, 5000, False),   # но не больше 100 м
    (40, -10, True), (60, -10, False),                         # отрицательная — как ноль
])
def test_is_on_place(dist, acc, ok):
    assert geo.POINT_RADIUS_M == 50 and geo.MAX_ACCURACY_M == 100
    assert geo.is_on_place(dist, acc) is ok


@pytest.mark.parametrize("meters, acc, expected", [
    (30, 10, (30, 10, geo.GEO_OK)),
    (230, 12, (230, 12, geo.GEO_FAR)),
    (80, 40, (80, 40, geo.GEO_OK)),            # погрешность
    (140, 3000, (140, 3000, geo.GEO_OK)),      # кэп: 140 ≤ 50 + 100
    (160, 3000, (160, 3000, geo.GEO_FAR)),     # кэп: 160 > 50 + 100
    (20, None, (20, None, geo.GEO_OK)),        # погрешность не прислали
])
def test_assess(meters, acc, expected):
    assert geo.assess(P_LAT, P_LON, *north(meters), acc) == expected


def test_assess_returns_no_coordinates():
    lat, lon = 10.5012345, 20.2498765
    result = geo.assess(P_LAT, P_LON, lat, lon, 7.4)
    assert result == (round(geo.distance_m(P_LAT, P_LON, lat, lon)), 7, geo.GEO_FAR)
    assert not any("10.50123" in str(x) or "20.24987" in str(x) for x in result)


@pytest.mark.parametrize("lat, lon, ok", [
    (0, 0, True), (90, 180, True), (-90, -180, True), (90.1, 0, False), (0, 180.5, False),
    (float("nan"), 0, False), (None, 0, False), ("x", 0, False),
])
def test_valid_point(lat, lon, ok):
    assert geo.valid_point(lat, lon) is ok


# --- запись расстояния к отметке ---

def test_set_attendance_geo_writes_meters_once(tg):
    run(db.add_attendance(WORKER, "Абая", TS, "2026-10-04", ""))
    mark_id = run(db.get_attendance(WORKER, "2026-10-04"))[0]["id"]
    assert run(db.get_attendance(WORKER, "2026-10-04"))[0]["geo_note"] == ""   # не проверялось
    assert run(db.set_attendance_geo(mark_id, *geo.assess(P_LAT, P_LON, *north(230), 12)))
    assert not run(db.set_attendance_geo(mark_id, 5, None, geo.GEO_OK))         # первая проверка остаётся
    assert not run(db.set_attendance_geo(mark_id + 100, 5, None, geo.GEO_OK))   # нет такой отметки
    row = run(db.get_attendance(WORKER, "2026-10-04"))[0]
    assert (row["geo_m"], row["geo_acc"], row["geo_note"]) == (230, 12, geo.GEO_FAR)


def test_attendance_has_no_place_for_coordinates(tg):
    con = sqlite3.connect(db.DB_FILE)
    columns = [r[1] for r in con.execute("PRAGMA table_info(attendance)").fetchall()]
    con.close()
    assert columns == ["id", "user_id", "branch", "ts", "date_str", "note", "geo_m", "geo_acc", "geo_note"]


# --- /setpoint ---

@pytest.fixture
def branch(tg):
    register(tg, WORKER, name="Тест Работник", branch="Абая")
    register(tg, MANAGER, name="Тест Менеджер", branch="Абая", position="Менеджер")
    run(db.update_user_role(MANAGER, db.ROLE_MANAGER))
    return tg


def test_setpoint_only_for_branch_admin_and_superadmin(branch):
    for uid in (WORKER, MANAGER):
        assert branch.texts_to(branch.send(uid, "/setpoint"), uid) == [B.SETPOINT_NO_RIGHTS_TEXT]
        assert branch.texts_to(branch.press(uid, "setpoint:Абая"), uid) == []   # подделанная кнопка
        send_location(branch, uid, P_LAT, P_LON)
    assert run(db.get_branch_point("Абая")) is None
    assert "/setpoint" not in branch.texts_to(branch.send(MANAGER, "/help"), MANAGER)[0]


def test_branch_admin_sets_own_branch_point(tg):
    register(tg, BOSS, name="Тест Управляющий", branch="Гагарина")
    run(db.update_user_role(BOSS, db.ROLE_BRANCH_ADMIN))
    assert "/setpoint" in tg.texts_to(tg.send(BOSS, "/help"), BOSS)[0]
    text = tg.texts_to(tg.send(BOSS, "/setpoint"), BOSS)[0]
    assert "«Гагарина»" in text and "не задана" in text and "/cancel" in text
    assert tg.texts_to(tg.send(BOSS, "просто текст"), BOSS) == [B.SETPOINT_WAIT_TEXT]
    replies = send_location(tg, BOSS, 11.125, 22.5, acc=5)
    assert "сохранена" in tg.texts_to(replies, BOSS)[0]
    point = run(db.get_branch_point("Гагарина"))
    assert (point["lat"], point["lon"], point["updated_at"]) == (11.125, 22.5, TS)
    assert run(db.get_branch_point("Абая")) is None
    # чужой филиал — нельзя, даже подделанной кнопкой
    tg.press(BOSS, "setpoint:Абая")
    assert run(B.bot.get_state(BOSS, BOSS)) is None
    send_location(tg, BOSS, P_LAT, P_LON)
    assert run(db.get_branch_point("Абая")) is None
    # повторно — точка заменяется
    assert "новая её заменит" in tg.texts_to(tg.send(BOSS, "/setpoint"), BOSS)[0]
    send_location(tg, BOSS, 11.25, 22.5, ts=TS + 60)
    assert run(db.get_branch_point("Гагарина"))["lat"] == 11.25


def test_superadmin_picks_branch(tg):
    replies = tg.send(ADMIN_ID, "/setpoint")
    buttons = [b["callback_data"] for row in json.loads(replies[-1]["reply_markup"])["inline_keyboard"] for b in row]
    assert buttons == ["setpoint:Гагарина", "setpoint:Абая", "cancel_action"]
    tg.press(ADMIN_ID, "setpoint:Абая")
    send_location(tg, ADMIN_ID, P_LAT, P_LON, venue=True)   # место с карты — для точки филиала можно
    assert run(db.get_branch_point("Абая"))["lat"] == P_LAT
    assert run(db.get_branch_point("Гагарина")) is None


def test_setpoint_cancel_and_bad_coords(tg):
    tg.send(ADMIN_ID, "/setpoint")
    tg.press(ADMIN_ID, "setpoint:Абая")
    replies = send_location(tg, ADMIN_ID, 95.0, 0.0)
    assert B.GEO_BAD_TEXT in tg.texts_to(replies, ADMIN_ID)[0]   # остаёмся на шаге
    assert run(B.bot.get_state(ADMIN_ID, ADMIN_ID)) is not None
    tg.send(ADMIN_ID, "/cancel")
    send_location(tg, ADMIN_ID, P_LAT, P_LON)
    assert run(db.get_branch_point("Абая")) is None


def test_demoted_admin_cannot_finish_setpoint(tg):
    register(tg, BOSS2, name="Тест Бывший", branch="Абая")
    run(db.update_user_role(BOSS2, db.ROLE_BRANCH_ADMIN))
    tg.send(BOSS2, "/setpoint")
    run(db.update_user_role(BOSS2, db.ROLE_WORKER))
    replies = send_location(tg, BOSS2, P_LAT, P_LON)
    assert tg.texts_to(replies, BOSS2) == [B.SETPOINT_NO_RIGHTS_TEXT]
    assert run(db.get_branch_point("Абая")) is None


# --- обезличивание ---

def test_worker_coordinates_are_not_stored_or_logged(branch, caplog):
    run(db.set_branch_point("Абая", P_LAT, P_LON, TS))
    lat, lon = 10.5012345, 20.2498765           # выдуманные, с узнаваемыми цифрами
    with caplog.at_level(logging.DEBUG):        # все логгеры, вплоть до DEBUG aiosqlite
        replies = send_location(branch, WORKER, lat, lon, acc=7)   # сотрудник прислал геопозицию в чат
        run(db.add_attendance(WORKER, "Абая", TS, "2026-10-04", ""))
        mark_id = run(db.get_attendance(WORKER, "2026-10-04"))[0]["id"]
        run(db.set_attendance_geo(mark_id, *geo.assess(P_LAT, P_LON, lat, lon, 7)))
    needles = ("10.50123", "20.24987", "10,50123", "20,24987")
    all_logs = " ".join(r.getMessage() for r in caplog.records)
    assert not any(n in all_logs for n in needles)
    assert not any(n in (r["text"] or "") for r in replies for n in needles)
    con = sqlite3.connect(db.DB_FILE)
    dump = "\n".join(con.iterdump())
    con.close()
    assert not any(n in dump for n in needles)
    assert str(P_LAT) in dump                   # а точка филиала — есть


def test_setpoint_logs_have_no_names_or_ids(tg, caplog):
    register(tg, BOSS, name="Тест Управляющий", branch="Абая")
    run(db.update_user_role(BOSS, db.ROLE_BRANCH_ADMIN))
    with caplog.at_level(logging.DEBUG, logger="bot"):
        tg.send(BOSS, "/setpoint")
        send_location(tg, BOSS, P_LAT, P_LON)
    bot_logs = " ".join(r.getMessage() for r in caplog.records if r.name == "bot")
    assert B.uid_tag(BOSS) in bot_logs
    for n in (str(BOSS), "Тест Управляющий"):
        assert n not in bot_logs


# --- миграция 3 → 4 ---

def test_migration_v3_to_v4(tmp_path, monkeypatch):
    path = tmp_path / "v3.db"
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE users (telegram_id INTEGER PRIMARY KEY, full_name TEXT NOT NULL, branch TEXT NOT NULL,
                            position TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'worker',
                            status TEXT NOT NULL DEFAULT 'active');
        CREATE TABLE schedules (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
                                date_str TEXT NOT NULL, shift_time TEXT NOT NULL);
        CREATE UNIQUE INDEX idx_schedules_user_date ON schedules(user_id, date_str);
        CREATE TABLE schedule_requests (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
                                        date_str TEXT NOT NULL, desired_time TEXT NOT NULL,
                                        status TEXT NOT NULL DEFAULT 'PENDING');
        CREATE TABLE system_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE attendance (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
                                 branch TEXT NOT NULL, ts INTEGER NOT NULL, date_str TEXT NOT NULL,
                                 note TEXT NOT NULL DEFAULT '');
        INSERT INTO users VALUES (5, 'Тест Старый', 'Абая', 'Бариста', 'worker', 'active');
        INSERT INTO attendance (user_id, branch, ts, date_str, note)
            VALUES (5, 'Абая', 1790000000, '2026-09-21', 'опоздание 3 мин');
        PRAGMA user_version = 3;
    """)
    con.commit()
    con.close()
    monkeypatch.setattr(db, "DB_FILE", str(path))

    run(db.init_db(ADMIN_ID, today=date(2026, 12, 1)))

    assert (tmp_path / "v3.db.bak-20261201").exists()
    con = sqlite3.connect(path)
    assert con.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION == 6
    columns = [r[1] for r in con.execute("PRAGMA table_info(attendance)").fetchall()]
    assert columns == ["id", "user_id", "branch", "ts", "date_str", "note", "geo_m", "geo_acc", "geo_note"]
    assert con.execute("SELECT note, geo_m, geo_acc, geo_note FROM attendance").fetchall() == \
        [("опоздание 3 мин", None, None, "")]
    point_cols = [r[1] for r in con.execute("PRAGMA table_info(branch_points)").fetchall()]
    assert point_cols == ["branch", "lat", "lon", "updated_at"]
    con.close()

    run(db.init_db(ADMIN_ID, today=date(2026, 12, 2)))   # повторный запуск ничего не ломает
    assert sorted(p.name for p in tmp_path.iterdir()) == ["v3.db", "v3.db.bak-20261201"]
