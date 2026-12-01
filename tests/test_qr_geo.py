"""QR-отметка, шаг 2: геопозиция после отметки (на месте / под вопросом), точка филиала /setpoint,
миграция 4. Все данные выдуманные: имена тестовые, координаты — произвольная точка."""
import json
import logging
import sqlite3
from datetime import date

import pytest

import bot as B
import db
import geo
from conftest import ADMIN_ID, register, run
from test_qr_checkin import TODAY, at, marks, payload, qr_settings, scan  # noqa: F401 (qr_settings — фикстура)

WORKER, WORKER2, MANAGER, BOSS, BOSS2 = 900000011, 900000012, 900000013, 900000014, 900000015
# Выдуманная точка филиала и шаг «метр к северу» (1° широты ≈ 111 195 м)
P_LAT, P_LON = 10.5, 20.25
M = 1 / 111_195


def north(meters):
    """Координаты в meters метрах к северу от точки филиала."""
    return P_LAT + meters * M, P_LON


def send_location(tg, user_id, lat, lon, ts, live=900, acc=None, forwarded=False, venue=False):
    """Пользователь присылает геопозицию. live — live_period (None — обычная точка)."""
    loc = {"latitude": lat, "longitude": lon}
    if live:
        loc["live_period"] = live
    if acc is not None:
        loc["horizontal_accuracy"] = acc
    uid = tg._next_id()
    msg = {"message_id": uid, "date": ts, "location": loc,
           "chat": {"id": user_id, "type": "private"},
           "from": {"id": user_id, "is_bot": False, "first_name": "Test"}}
    if forwarded:
        msg["forward_origin"] = {"type": "hidden_user", "date": ts - 100, "sender_user_name": "Тест Другой"}
    if venue:
        msg["venue"] = {"location": loc, "title": "Тест-кафе", "address": "Тестовая, 1"}
    return tg._run({"update_id": uid, "message": msg})


@pytest.fixture
def branch(tg):
    """Филиал «Абая» с точкой: два работника и менеджер."""
    register(tg, WORKER, name="Тест Работник", branch="Абая")
    register(tg, WORKER2, name="Тест Второй", branch="Абая")
    register(tg, MANAGER, name="Тест Менеджер", branch="Абая", position="Менеджер")
    run(db.update_user_role(MANAGER, db.ROLE_MANAGER))
    run(db.set_branch_point("Абая", P_LAT, P_LON, at(8, 0)))
    return tg


T0 = at(9, 0)


def checkin(tg, user_id=WORKER):
    return scan(tg, user_id, payload(ts=T0), T0)


def geo_row(user_id=WORKER):
    r = marks(user_id)[0]
    return r["geo_m"], r["geo_acc"], r["geo_note"]


# --- чистые функции ---

def test_distance_haversine():
    assert geo.distance_m(P_LAT, P_LON, P_LAT, P_LON) == 0
    assert geo.distance_m(0, 0, 1, 0) == pytest.approx(111_195, abs=1)        # 1° по меридиану
    assert geo.distance_m(0, 0, 0, 90) == pytest.approx(10_007_543, abs=1)    # четверть экватора
    assert geo.distance_m(0, 0, 0, 180) == pytest.approx(20_015_087, abs=1)   # противоположная точка
    assert geo.distance_m(*north(230), P_LAT, P_LON) == pytest.approx(230, abs=0.5)
    # на широте 60° градус долготы вдвое короче
    assert geo.distance_m(60, 0, 60, 1) == pytest.approx(55_597, rel=0.001)
    assert geo.distance_m(1, 2, 3, 4) == geo.distance_m(3, 4, 1, 2)


@pytest.mark.parametrize("dist, acc, ok", [
    (50, None, True), (50.4, 0, False), (51, None, False),
    (80, 40, True), (91, 40, False),                     # погрешность добавляется к 50 м
    (150, 100, True), (150, 5000, True), (151, 5000, False),  # но не больше 100 м
    (40, -10, True), (60, -10, False),                   # отрицательная — как ноль
])
def test_is_on_place(dist, acc, ok):
    assert geo.POINT_RADIUS_M == 50 and geo.MAX_ACCURACY_M == 100
    assert geo.is_on_place(dist, acc) is ok


def test_window_is_one_minute():
    assert geo.GEO_WINDOW_SECONDS == 60


@pytest.mark.parametrize("lat, lon, ok", [
    (0, 0, True), (90, 180, True), (-90, -180, True), (90.1, 0, False), (0, 180.5, False),
    (float("nan"), 0, False), (None, 0, False), ("x", 0, False),
])
def test_valid_point(lat, lon, ok):
    assert geo.valid_point(lat, lon) is ok


# --- отметка и геопозиция ---

def test_checkin_with_point_asks_for_live_location(branch):
    replies = checkin(branch)
    to_worker = branch.texts_to(replies, WORKER)
    assert len(to_worker) == 2 and to_worker[0].startswith("✅ Пришёл: 09:00, филиал «Абая»")
    assert to_worker[1] == B.GEO_ASK_TEXT
    assert "Сохраним только расстояние до точки, не ваше местоположение" in to_worker[1]
    assert "60 секунд" in to_worker[1] and "Транслировать геопозицию" in to_worker[1]
    assert "точка не настроена" not in branch.texts_to(replies, MANAGER)[0]
    assert geo_row() == (None, None, db.GEO_MISSING)


def test_on_place_live(branch):
    checkin(branch)
    replies = send_location(branch, WORKER, *north(30), T0 + 20, acc=10)
    assert branch.texts_to(replies, WORKER)[0].startswith("📍 Вы на месте (~30 м от точки)")
    assert branch.texts_to(replies, MANAGER) == []          # на месте — руководителю ничего
    assert geo_row() == (30, 10, db.GEO_OK)


def test_far_is_questionable_not_refused(branch):
    checkin(branch)
    replies = send_location(branch, WORKER, *north(230), T0 + 30, acc=12)
    text = branch.texts_to(replies, WORKER)[0]
    assert "~230 м от точки" in text and "под вопросом: далеко" in text
    assert branch.texts_to(replies, MANAGER) == ["📍 <b>Под вопросом:</b> Тест Работник, ~230 м от точки, "
                                                 "погрешность ±12 м"]
    assert geo_row() == (230, 12, "под вопросом: далеко")
    assert len(marks(WORKER)) == 1                          # отметка осталась


def test_accuracy_extends_radius(branch):
    checkin(branch)
    send_location(branch, WORKER, *north(80), T0 + 5, acc=40)
    assert geo_row() == (80, 40, db.GEO_OK)


def test_accuracy_is_capped(branch):
    checkin(branch)
    checkin(branch, WORKER2)
    send_location(branch, WORKER, *north(140), T0 + 5, acc=3000)   # 140 ≤ 50 + 100
    send_location(branch, WORKER2, *north(160), T0 + 5, acc=3000)  # 160 > 50 + 100
    assert geo_row(WORKER) == (140, 3000, db.GEO_OK)
    assert geo_row(WORKER2) == (160, 3000, "под вопросом: далеко")


def test_static_point_is_questionable(branch):
    checkin(branch)
    replies = send_location(branch, WORKER, *north(10), T0 + 10, live=None)
    text = branch.texts_to(replies, WORKER)[0]
    assert "не трансляция" in text and "В следующий раз отправьте трансляцию" in text
    to_manager = branch.texts_to(replies, MANAGER)
    assert len(to_manager) == 1 and "Тест Работник, ~10 м от точки" in to_manager[0]
    assert "не трансляция" in to_manager[0]
    assert geo_row() == (10, None, "под вопросом: не трансляция")


def test_static_and_far(branch):
    checkin(branch)
    send_location(branch, WORKER, *north(500), T0 + 10, live=None)
    assert geo_row() == (500, None, "под вопросом: далеко, не трансляция")


def test_forwarded_and_venue_not_counted(branch):
    checkin(branch)
    replies = send_location(branch, WORKER, *north(5), T0 + 10, forwarded=True)
    assert branch.texts_to(replies, WORKER) == [B.GEO_FORWARDED_TEXT]
    replies = send_location(branch, WORKER, *north(5), T0 + 15, live=None, venue=True)
    assert branch.texts_to(replies, WORKER) == [B.GEO_FORWARDED_TEXT]
    assert branch.texts_to(replies, MANAGER) == []
    assert geo_row() == (None, None, db.GEO_MISSING)
    # своя трансляция в пределах минуты — засчитана
    send_location(branch, WORKER, *north(5), T0 + 40)
    assert geo_row() == (5, None, db.GEO_OK)


def test_later_than_one_minute(branch):
    checkin(branch)
    checkin(branch, WORKER2)
    replies = send_location(branch, WORKER, *north(5), T0 + 61)
    assert branch.texts_to(replies, WORKER) == [B.GEO_LATE_TEXT]
    assert geo_row(WORKER) == (None, None, db.GEO_MISSING)   # так и осталось «под вопросом»
    send_location(branch, WORKER2, *north(5), T0 + 60)        # ровно минута — ещё в срок
    assert geo_row(WORKER2) == (5, None, db.GEO_OK)


def test_location_does_not_touch_other_persons_mark(branch):
    checkin(branch)
    replies = send_location(branch, WORKER2, *north(5), T0 + 10)   # у WORKER2 отметки нет
    assert branch.texts_to(replies, WORKER2) == [B.GEO_NO_MARK_TEXT]
    assert geo_row(WORKER) == (None, None, db.GEO_MISSING)
    assert marks(WORKER2) == []


def test_location_sent_before_mark_is_not_counted(branch):
    checkin(branch)
    replies = send_location(branch, WORKER, *north(5), T0 - 1)   # время сообщения — до отметки
    assert branch.texts_to(replies, WORKER) == [B.GEO_NO_MARK_TEXT]
    assert geo_row() == (None, None, db.GEO_MISSING)


def test_yesterdays_mark_is_not_used(branch):
    yesterday = date(2026, 10, 3)
    run(db.add_attendance(WORKER, "Абая", at(9, 0, day=yesterday), "2026-10-03", "", db.GEO_MISSING))
    replies = send_location(branch, WORKER, *north(5), T0 + 10)
    assert branch.texts_to(replies, WORKER) == [B.GEO_NO_MARK_TEXT]


def test_only_first_location_counts(branch):
    checkin(branch)
    send_location(branch, WORKER, *north(300), T0 + 10)
    replies = send_location(branch, WORKER, *north(5), T0 + 20)
    assert branch.texts_to(replies, WORKER) == [B.GEO_ALREADY_TEXT]
    assert geo_row() == (300, None, "под вопросом: далеко")


def test_no_point_marks_without_asking(tg):
    register(tg, WORKER, name="Тест Работник", branch="Гагарина")
    register(tg, MANAGER, name="Тест Менеджер", branch="Гагарина")
    run(db.update_user_role(MANAGER, db.ROLE_MANAGER))
    replies = scan(tg, WORKER, payload("gagarina", ts=T0), T0)
    to_worker = tg.texts_to(replies, WORKER)
    assert len(to_worker) == 1 and to_worker[0].startswith("✅ Пришёл: 09:00, филиал «Гагарина»")  # не просим
    assert "📍 точка не настроена" in tg.texts_to(replies, MANAGER)[0]
    assert geo_row() == (None, None, db.GEO_NO_POINT)
    replies = send_location(tg, WORKER, *north(5), T0 + 10)
    assert tg.texts_to(replies, WORKER) == [B.GEO_NOT_NEEDED_TEXT]
    assert geo_row() == (None, None, db.GEO_NO_POINT)


# --- /setpoint ---

def test_setpoint_only_for_branch_admin_and_superadmin(branch):
    for uid in (WORKER, MANAGER):
        assert branch.texts_to(branch.send(uid, "/setpoint"), uid) == [B.SETPOINT_NO_RIGHTS_TEXT]
        assert branch.texts_to(branch.press(uid, "setpoint:Абая"), uid) == []
    assert "/setpoint" not in branch.texts_to(branch.send(MANAGER, "/help"), MANAGER)[0]


def test_branch_admin_sets_own_branch_point(tg):
    register(tg, BOSS, name="Тест Управляющий", branch="Гагарина")
    run(db.update_user_role(BOSS, db.ROLE_BRANCH_ADMIN))
    assert "/setpoint" in tg.texts_to(tg.send(BOSS, "/help"), BOSS)[0]
    text = tg.texts_to(tg.send(BOSS, "/setpoint"), BOSS)[0]
    assert "«Гагарина»" in text and "не задана" in text
    assert tg.texts_to(tg.send(BOSS, "просто текст"), BOSS) == [B.SETPOINT_WAIT_TEXT]
    replies = send_location(tg, BOSS, 11.125, 22.5, at(8, 0), live=None, acc=5)
    assert "сохранена" in tg.texts_to(replies, BOSS)[0]
    point = run(db.get_branch_point("Гагарина"))
    assert (point["lat"], point["lon"], point["updated_at"]) == (11.125, 22.5, at(8, 0))
    assert run(db.get_branch_point("Абая")) is None
    # чужой филиал — нельзя, даже подделанной кнопкой
    replies = tg.press(BOSS, "setpoint:Абая")
    assert run(db.get_branch_point("Абая")) is None
    assert run(B.bot.get_state(BOSS, BOSS)) is None


def test_superadmin_picks_branch(tg):
    replies = tg.send(ADMIN_ID, "/setpoint")
    buttons = [b["callback_data"] for row in json.loads(replies[-1]["reply_markup"])["inline_keyboard"] for b in row]
    assert buttons == ["setpoint:Гагарина", "setpoint:Абая", "cancel_action"]
    tg.press(ADMIN_ID, "setpoint:Абая")
    send_location(tg, ADMIN_ID, P_LAT, P_LON, at(8, 0), live=None, venue=True)   # место с карты — можно
    assert run(db.get_branch_point("Абая"))["lat"] == P_LAT


def test_setpoint_cancel_and_bad_coords(tg):
    tg.send(ADMIN_ID, "/setpoint")
    tg.press(ADMIN_ID, "setpoint:Абая")
    replies = send_location(tg, ADMIN_ID, 95.0, 0.0, at(8, 0), live=None)
    assert B.GEO_BAD_TEXT in tg.texts_to(replies, ADMIN_ID)[0]   # остаёмся на шаге
    tg.send(ADMIN_ID, "/cancel")
    send_location(tg, ADMIN_ID, P_LAT, P_LON, at(8, 0), live=None)
    assert run(db.get_branch_point("Абая")) is None


def test_demoted_admin_cannot_finish_setpoint(tg):
    register(tg, BOSS2, name="Тест Бывший", branch="Абая")
    run(db.update_user_role(BOSS2, db.ROLE_BRANCH_ADMIN))
    tg.send(BOSS2, "/setpoint")
    run(db.update_user_role(BOSS2, db.ROLE_WORKER))
    replies = send_location(tg, BOSS2, P_LAT, P_LON, at(8, 0), live=None)
    assert tg.texts_to(replies, BOSS2) == [B.SETPOINT_NO_RIGHTS_TEXT]
    assert run(db.get_branch_point("Абая")) is None


# --- обезличивание ---

def test_worker_coordinates_go_nowhere(branch, caplog, tmp_path):
    lat, lon = 10.5012345, 20.2498765           # выдуманные, с узнаваемыми цифрами
    with caplog.at_level(logging.DEBUG):
        checkin(branch)
        replies = send_location(branch, WORKER, lat, lon, T0 + 10, acc=7)
        replies += send_location(branch, WORKER2, lat, lon, T0 + 10)   # без отметки
    needles = ("10.50123", "20.24987", "10,50123", "20,24987")
    all_logs = " ".join(r.getMessage() for r in caplog.records)   # все логгеры, вплоть до DEBUG aiosqlite
    assert not any(n in all_logs for n in needles)
    bot_logs = " ".join(r.getMessage() for r in caplog.records if r.name == "bot")
    assert B.uid_tag(WORKER) in bot_logs
    for n in (str(WORKER), "Тест Работник"):
        assert n not in bot_logs
    for r in replies:                             # ни сотруднику, ни руководителю
        assert not any(n in (r["text"] or "") for n in needles)
    con = sqlite3.connect(db.DB_FILE)
    dump = "\n".join(con.iterdump())
    con.close()
    assert not any(n in dump for n in needles)
    assert str(P_LAT) in dump                     # а точка филиала — есть
    assert geo_row()[0] == round(geo.distance_m(P_LAT, P_LON, lat, lon))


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
    assert con.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION == 4
    columns = [r[1] for r in con.execute("PRAGMA table_info(attendance)").fetchall()]
    assert columns == ["id", "user_id", "branch", "ts", "date_str", "note", "geo_m", "geo_acc", "geo_note"]
    assert con.execute("SELECT note, geo_m, geo_acc, geo_note FROM attendance").fetchall() == \
        [("опоздание 3 мин", None, None, "")]
    point_cols = [r[1] for r in con.execute("PRAGMA table_info(branch_points)").fetchall()]
    assert point_cols == ["branch", "lat", "lon", "updated_at"]
    con.close()

    run(db.init_db(ADMIN_ID, today=date(2026, 12, 2)))   # повторный запуск ничего не ломает
    assert sorted(p.name for p in tmp_path.iterdir()) == ["v3.db", "v3.db.bak-20261201"]
