"""Правила места при отметке (урок 18.12) — одинаковые для QR и NFC:
1) ≤ 90 м + погрешность телефона (не больше 100 м) — «на месте»;
2) дальше, до 190 м, — приход записан «под вопросом»;
3) дальше 190 м — отказ, ничего не записано;
4) без геопозиции — отказ без объяснения причины, ничего не записано.
Точка филиала не задана — домашнее задание ученика, здесь не проверяется.
Все люди, филиалы, ID и координаты выдуманные."""
import json
import logging
import math
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

import bot as B
import db
import geo
import nfc
import qr
from conftest import run
from test_qr_checkin import at, TODAY

SECRET = "test-rules-secret-not-real"
WORKER, BOSS = 3001, 3002
DEV = "e5" * 32
P_LAT, P_LON = 10.5, 20.25          # выдуманная точка филиала
KINDS = ["qr", "nfc"]


@pytest.fixture
def rules_bot(tg, monkeypatch):
    monkeypatch.setattr(B, "QR_SECRET_KEY", SECRET)
    monkeypatch.setattr(B, "WEBAPP_URL", "https://example.org/app/")
    monkeypatch.setattr(B, "BRANCHES", ["Branch R"])
    monkeypatch.setattr(B, "BRANCH_CODES", {"Branch R": "branchr"})
    monkeypatch.setattr(B, "_bot_username", None)

    async def fake_get_me():
        return SimpleNamespace(username="rules_test_bot")

    monkeypatch.setattr(B.bot, "get_me", fake_get_me)
    run(db.add_user(WORKER, "Test Rules Worker", "Branch R", "Barista"))
    run(db.add_user(BOSS, "Test Rules Boss", "Branch R", "Boss", db.ROLE_BRANCH_ADMIN))
    run(db.set_branch_point("Branch R", P_LAT, P_LON, at(8, 0)))
    run(db.agree_consent(WORKER, B.CONSENT_VERSION, at(8, 0)))
    return tg


def north(meters: float) -> float:
    """Широта места в `meters` к северу от точки филиала: по меридиану расстояние = R·Δφ."""
    return P_LAT + math.degrees(meters / geo.EARTH_RADIUS_M)


def code(kind: str, ts: int) -> str:
    return qr.make_payload(SECRET, "branchr", ts) if kind == "qr" else nfc.make_payload(SECRET, "branchr")


def send(tg, kind, ts=None, **fields):
    """sendData мини-приложения: QR — «📷 Отметиться», NFC — «✅ Подтвердить приход».
    lat / lon / acc — только те, что переданы (без них — как телефон без геопозиции)."""
    ts = at(9, 2) if ts is None else ts
    data = {"kind": "checkin", "code": code(kind, ts), "dev": DEV, **fields}
    button = B.BTN_CHECKIN if kind == "qr" else B.BTN_NFC_CONFIRM
    uid = tg._next_id()
    return tg._run({"update_id": uid, "message": {
        "message_id": uid, "date": ts,
        "web_app_data": {"button_text": button, "data": json.dumps(data)},
        "chat": {"id": WORKER, "type": "private"},
        "from": {"id": WORKER, "is_bot": False, "first_name": "Test"}}})


def send_at(tg, kind, meters, acc=7, ts=None):
    return send(tg, kind, ts=ts, lat=north(meters), lon=P_LON, acc=acc)


def tap_sticker(tg):
    """Телефон прочитал NFC-метку: «/start nfc_…» → кнопка «✅ Подтвердить приход» и «❌ Отмена»."""
    uid = tg._next_id()
    return tg._run({"update_id": uid, "message": {
        "message_id": uid, "date": at(9, 1), "text": f"/start {code('nfc', at(9, 1))}",
        "chat": {"id": WORKER, "type": "private"},
        "from": {"id": WORKER, "is_bot": False, "first_name": "Test"},
        "entities": [{"type": "bot_command", "offset": 0, "length": len("/start")}]}})


def marks():
    return run(db.get_attendance(WORKER, TODAY))


def keyboard(replies):
    """Reply-клавиатура последнего ответа сотруднику (None — клавиатуру не меняли)."""
    for r in reversed(replies):
        if r["chat_id"] == str(WORKER) and r["reply_markup"]:
            return json.dumps(json.loads(r["reply_markup"]).get("keyboard"), ensure_ascii=False)
    return None


def test_constants_and_distance_helper():
    assert (geo.POINT_RADIUS_M, geo.MAX_ACCURACY_M, geo.REFUSE_RADIUS_M) == (90, 100, 190)
    for meters in (89.7, 150, 190.3):
        assert abs(geo.distance_m(P_LAT, P_LON, north(meters), P_LON) - meters) < 1e-6


# --- 1 и 2: приход записан ---

@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("meters, acc, note", [
    (0, 7, geo.GEO_OK),
    (89.7, None, geo.GEO_OK), (90.3, None, geo.GEO_FAR),      # 1: 90 м, погрешность не прислали
    (89.7, 0, geo.GEO_OK), (90.3, 0, geo.GEO_FAR),
    (119.7, 30, geo.GEO_OK), (120.3, 30, geo.GEO_FAR),        # 1: 90 м + погрешность 30 м
    (189.7, 100, geo.GEO_OK), (189.7, 5000, geo.GEO_OK),      # 1: погрешность — не больше 100 м
    (150, 7, geo.GEO_FAR), (189.7, 7, geo.GEO_FAR),           # 2: до 190 м — «под вопросом»
    (89.7, -5, geo.GEO_OK), (100, -5, geo.GEO_FAR),           # негодная погрешность не расширяет границу
    (100, "50", geo.GEO_FAR), (100, True, geo.GEO_FAR),
    (100, float("nan"), geo.GEO_FAR), (100, float("inf"), geo.GEO_FAR),
])
def test_recorded_on_place_or_questionable(rules_bot, kind, meters, acc, note):
    replies = send_at(rules_bot, kind, meters, acc)
    row = marks()[0]
    assert (row["geo_m"], row["geo_note"]) == (round(meters), note)
    text = rules_bot.texts_to(replies, WORKER)[0]
    assert text.startswith("✅ Пришёл: 09:02, филиал «Branch R»")
    if note == geo.GEO_OK:
        assert text.endswith(f"\n📍 {geo.GEO_OK}")
    else:
        assert text.endswith(f"\n⚠️ 📍 под вопросом: ~{round(meters)} м от точки")
    to_boss = rules_bot.texts_to(replies, BOSS)
    assert len(to_boss) == 1 and "Test Rules Worker" in to_boss[0]
    assert B.BTN_MY_SCHEDULE in keyboard(replies)                # главное меню вернулось


# --- 3: дальше 190 м — отказ ---

@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("meters, acc", [
    (190.3, 7), (190.3, None), (190.3, 100), (190.3, 5000),   # 190,3 м округляется до 190, но это уже дальше
    (230, 7), (5000, 5000),
])
def test_farther_than_190_is_refused(rules_bot, kind, meters, acc):
    replies = send_at(rules_bot, kind, meters, acc)
    assert rules_bot.texts_to(replies, WORKER) == [B.CHECKIN_TOO_FAR_TEXT]
    assert "приход не записан" in B.CHECKIN_TOO_FAR_TEXT and "обратитесь к администратору" in B.CHECKIN_TOO_FAR_TEXT
    assert marks() == [] and rules_bot.texts_to(replies, BOSS) == []
    assert keyboard(replies) is None                             # клавиатура прежняя: можно повторить


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("meters, acc, note", [
    (190.0, 7, geo.GEO_FAR), (190.0, 100, geo.GEO_OK),       # ровно 190 м — ещё записывается
    (190.000001, 100, None),                                 # чуть дальше — уже отказ
])
def test_exactly_190_m(rules_bot, monkeypatch, kind, meters, acc, note):
    """Точная граница: north() даёт расстояние с ошибкой ~1e-9 м, поэтому подменяем само расстояние."""
    monkeypatch.setattr(geo, "distance_m", lambda *args: meters)
    replies = send(rules_bot, kind, lat=P_LAT, lon=P_LON, acc=acc)
    if note is None:
        assert rules_bot.texts_to(replies, WORKER) == [B.CHECKIN_TOO_FAR_TEXT] and marks() == []
    else:
        assert (marks()[0]["geo_m"], marks()[0]["geo_note"]) == (190, note)


# --- 4: без геопозиции — отказ, причину не называем ---

@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("fields", [
    {},                                                          # полей нет вовсе
    {"lat": None, "lon": None, "acc": None},                     # телефон не дал геопозицию
    {"lat": P_LAT, "lon": None}, {"lat": None, "lon": P_LON},
    {"lat": 91, "lon": P_LON}, {"lat": -90.5, "lon": P_LON}, {"lat": P_LAT, "lon": 180.5},
    {"lat": True, "lon": False}, {"lat": "10.5", "lon": "20.25"}, {"lat": [], "lon": {}},
    {"lat": float("nan"), "lon": P_LON}, {"lat": P_LAT, "lon": float("inf")},
])
def test_no_geolocation_is_refused_without_reason(rules_bot, kind, fields):
    replies = send(rules_bot, kind, **{"acc": 7, **fields})
    assert rules_bot.texts_to(replies, WORKER) == [B.CHECKIN_NO_GEO_TEXT]
    assert marks() == [] and rules_bot.texts_to(replies, BOSS) == []
    assert keyboard(replies) is None


def test_employee_is_not_told_why_without_geolocation():
    """Решение ученика: сотрудник видит только отказ — иначе подскажем подмену геопозиции."""
    text = B.CHECKIN_NO_GEO_TEXT.lower()
    assert "приход не записан" in text and "обратитесь к администратору" in text
    for hint in ("гео", "мест", "далеко", "📍"):
        assert hint not in text
    assert "геопозиц" not in B.CONSENT_TEXT.lower()
    page = (Path(B.BASE_DIR) / "webapp" / "checkin.html").read_text(encoding="utf-8")
    for hint in ("Геопозиция недоступна", "Разрешите её", "под вопросом", "Без геолокации"):
        assert hint not in page


# --- после отказа сотрудник не застревает ---

@pytest.mark.parametrize("kind", KINDS)
def test_retry_after_geolocation_turned_on(rules_bot, kind):
    if kind == "nfc":
        assert B.BTN_NFC_CONFIRM in keyboard(tap_sticker(rules_bot))
    replies = send(rules_bot, kind, lat=None, lon=None, acc=None)
    assert rules_bot.texts_to(replies, WORKER) == [B.CHECKIN_NO_GEO_TEXT] and marks() == []
    replies = send_at(rules_bot, kind, 10, ts=at(9, 4))         # геопозицию включили и нажали ещё раз
    assert rules_bot.texts_to(replies, WORKER)[0].startswith("✅ Пришёл: 09:04")
    assert marks()[0]["geo_note"] == geo.GEO_OK
    assert B.BTN_MY_SCHEDULE in keyboard(replies) and B.BTN_NFC_CONFIRM not in keyboard(replies)


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("cancel", ["❌ Отмена", "/cancel"])
@pytest.mark.parametrize("refused", ["far", "no_geo"])
def test_cancel_after_refusal_returns_main_menu(rules_bot, kind, cancel, refused):
    if kind == "nfc":
        tap_sticker(rules_bot)
    if refused == "far":
        send_at(rules_bot, kind, 230)
    else:
        send(rules_bot, kind)
    replies = rules_bot.send(WORKER, cancel)
    menu = keyboard(replies)
    assert B.BTN_MY_SCHEDULE in menu and B.BTN_NFC_CONFIRM not in menu
    assert marks() == []


@pytest.mark.parametrize("kind", KINDS)
def test_refusal_keeps_no_coordinates_names_or_ids(rules_bot, kind, caplog):
    lat, lon = 10.5021234, 20.2500987                             # узнаваемые цифры, ~236 м
    with caplog.at_level(logging.DEBUG):
        replies = send(rules_bot, kind, lat=lat, lon=lon, acc=7)
        replies += send(rules_bot, kind, lat=None, lon=None, acc=None)
    assert rules_bot.texts_to(replies, WORKER) == [B.CHECKIN_TOO_FAR_TEXT, B.CHECKIN_NO_GEO_TEXT]
    logs = "\n".join(r.getMessage() for r in caplog.records)
    bot_logs = " ".join(r.getMessage() for r in caplog.records if r.name == "bot")
    with sqlite3.connect(db.DB_FILE) as con:
        dump = "\n".join(con.iterdump())
    for raw in (DEV, "10.5021234", "20.2500987"):
        assert raw not in dump and raw not in logs and raw not in json.dumps(replies)
    assert bot_logs.count("отказ") == 2 and B.uid_tag(WORKER) in bot_logs
    for private in (str(WORKER), "Test Rules Worker"):
        assert private not in bot_logs


# --- тексты для руководства описывают правила ---

def test_manager_texts_describe_the_rules(rules_bot):
    setpoint = rules_bot.texts_to(rules_bot.send(BOSS, "/setpoint"), BOSS)[0]
    rules_bot.send(BOSS, "/cancel")
    for part in ("QR и NFC", "не дальше 90 м", "не больше 100 м", "до 190 м", "«под вопросом»",
                 "Дальше 190 м или без геопозиции приход не записывается"):
        assert part in setpoint
    sticker_text = rules_bot.texts_to(rules_bot.send(BOSS, "/nfc"), BOSS)[0]
    assert "дальше 190 м или без геопозиции приход не записывается" in sticker_text
