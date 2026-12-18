"""Отметка прихода по NFC-метке: ссылка /nfc, «/start nfc_…», мини-приложение и общий путь с QR.
Все данные выдуманные: имена, филиалы, ID и координаты."""
import json
import logging
import re
import sqlite3
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

import bot as B
import db
import geo
import nfc
import point_screen
import qr
from conftest import ADMIN_ID, run
from test_qr_checkin import at, TODAY

SECRET = "test-nfc-secret-not-real"
BOT_NAME = "nfc_test_bot"
WEBAPP = "https://example.org/app/"
WORKER, BOSS, BOSS_B, MANAGER, WORKER_B, NEWBIE = 1001, 1002, 1003, 1004, 1005, 1006
DEV = "c3" * 32
P_LAT, P_LON = 10.5, 20.25          # выдуманная точка филиала
FAR_LAT = 10.5020684                # ~230 м к северу


@pytest.fixture
def nfc_bot(tg, monkeypatch):
    monkeypatch.setattr(B, "QR_SECRET_KEY", SECRET)
    monkeypatch.setattr(B, "WEBAPP_URL", WEBAPP)
    monkeypatch.setattr(B, "BRANCHES", ["Branch A", "Branch B"])
    monkeypatch.setattr(B, "BRANCH_CODES", {"Branch A": "brancha", "Branch B": "branchb"})
    monkeypatch.setattr(B, "_bot_username", None)

    async def fake_get_me():
        return SimpleNamespace(username=BOT_NAME)

    monkeypatch.setattr(B.bot, "get_me", fake_get_me)
    run(db.add_user(WORKER, "Test Worker", "Branch A", "Barista"))
    run(db.add_user(BOSS, "Test Boss", "Branch A", "Boss", db.ROLE_BRANCH_ADMIN))
    run(db.add_user(BOSS_B, "Test Boss B", "Branch B", "Boss", db.ROLE_BRANCH_ADMIN))
    run(db.add_user(MANAGER, "Test Manager", "Branch A", "Manager", db.ROLE_MANAGER))
    run(db.add_user(WORKER_B, "Test Worker B", "Branch B", "Barista"))
    return tg


def sticker(branch_code="brancha") -> str:
    return nfc.make_payload(SECRET, branch_code)


def start(tg, user_id, param, ts=None):
    """Телефон прочитал метку и открыл t.me/<бот>?start=<param>: бот получает «/start <param>»."""
    uid = tg._next_id()
    return tg._run({"update_id": uid, "message": {
        "message_id": uid, "date": at(9, 2) if ts is None else ts, "text": f"/start {param}",
        "chat": {"id": user_id, "type": "private"},
        "from": {"id": user_id, "is_bot": False, "first_name": "Test"},
        "entities": [{"type": "bot_command", "offset": 0, "length": len("/start")}]}})


def confirm(tg, user_id, code, ts=None, lat=P_LAT, lon=P_LON, acc=7, dev=DEV):
    """Кнопка «✅ Подтвердить приход» → checkin.html?mode=nfc → sendData того же вида, что у QR."""
    data = {"kind": "checkin", "code": code, "lat": lat, "lon": lon, "acc": acc, "dev": dev}
    uid = tg._next_id()
    return tg._run({"update_id": uid, "message": {
        "message_id": uid, "date": at(9, 2) if ts is None else ts,
        "web_app_data": {"button_text": B.BTN_NFC_CONFIRM, "data": json.dumps(data)},
        "chat": {"id": user_id, "type": "private"},
        "from": {"id": user_id, "is_bot": False, "first_name": "Test"}}})


def marks(user_id, date_str=TODAY):
    return run(db.get_attendance(user_id, date_str))


def keyboard(replies, chat_id):
    """Кнопки reply-клавиатуры последнего ответа пользователю."""
    for r in reversed(replies):
        if r["chat_id"] == str(chat_id) and r["reply_markup"]:
            return json.loads(r["reply_markup"]).get("keyboard")
    return None


def agree(user_id):
    run(db.agree_consent(user_id, B.CONSENT_VERSION, at(8, 0)))


# --- nfc.py ---

def test_payload_make_parse_verify():
    p = sticker()
    assert p.startswith("nfc_brancha_") and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", p)
    assert len(nfc.make_payload(SECRET, "a" * 20)) <= 64          # самый длинный код филиала
    assert sticker() == p                                          # метка постоянная
    code, sig = nfc.parse_payload(p)
    assert code == "brancha" and len(sig) == nfc.SIG_LEN
    assert nfc.verify(SECRET, "brancha", sig)
    assert not nfc.verify(SECRET, "branchb", sig)                  # подпись своя у каждого филиала
    assert not nfc.verify("another-secret", "brancha", sig)
    assert not nfc.verify(SECRET, "brancha", "0" * nfc.SIG_LEN)
    # QR и NFC не путаются между собой
    assert qr.parse_payload(p) is None
    assert nfc.parse_payload(qr.make_payload(SECRET, "brancha", at(9, 0))) is None


@pytest.mark.parametrize("bad", [None, "", 123, "nfc_", "nfc_brancha", "chk_brancha_0123456789",
                                 "nfc_Brancha_0123456789", "nfc_brancha_012345678", "nfc_brancha_0123456789a",
                                 "nfc_brancha_ABCDEF0123", "nfc_" + "a" * 21 + "_0123456789"])
def test_parse_rejects_bad_format(bad):
    assert nfc.parse_payload(bad) is None


def test_page_accepts_same_format_as_bot():
    page = (Path(B.BASE_DIR) / "webapp" / "checkin.html").read_text(encoding="utf-8")
    assert "params.get('mode') === 'nfc'" in page and "Отмечаем приход по метке…" in page
    assert "/^nfc_[a-z0-9]{1,20}_[0-9a-f]{10}$/" in page
    assert nfc._PAYLOAD_RE.pattern == r"nfc_([a-z0-9]{1,20})_([0-9a-f]{10})"


# --- /nfc ---

def test_branch_admin_gets_own_branch_link(nfc_bot):
    text = nfc_bot.texts_to(nfc_bot.send(BOSS, "/nfc"), BOSS)[0]
    assert "«Branch A»" in text and f"https://t.me/{BOT_NAME}?start={sticker()}" in text
    assert "NFC Tools" in text and "«Ссылка/URL»" in text
    assert "/setpoint" in text                                     # точка не задана — предупреждаем
    run(db.set_branch_point("Branch A", P_LAT, P_LON, at(8, 0)))
    assert "/setpoint" not in nfc_bot.texts_to(nfc_bot.send(BOSS, "/nfc"), BOSS)[0]


def test_superadmin_picks_any_branch(nfc_bot):
    replies = nfc_bot.send(ADMIN_ID, "/nfc")
    rows = json.loads(replies[-1]["reply_markup"])["inline_keyboard"]
    assert [b["callback_data"] for row in rows for b in row] == ["nfc:Branch A", "nfc:Branch B", "cancel_action"]
    text = nfc_bot.texts_to(nfc_bot.press(ADMIN_ID, "nfc:Branch B"), ADMIN_ID)[0]
    assert "«Branch B»" in text and sticker("branchb") in text


@pytest.mark.parametrize("user_id", [WORKER, MANAGER])
def test_worker_and_manager_are_refused(nfc_bot, user_id):
    assert nfc_bot.texts_to(nfc_bot.send(user_id, "/nfc"), user_id) == [B.NFC_NO_RIGHTS_TEXT]
    replies = nfc_bot.press(user_id, "nfc:Branch A")                # подделанная кнопка
    assert nfc_bot.texts_to(replies, user_id) == []
    assert not any("nfc_" in (r["text"] or "") for r in replies)


def test_branch_admin_of_other_branch_is_refused(nfc_bot):
    replies = nfc_bot.press(BOSS_B, "nfc:Branch A")
    assert nfc_bot.texts_to(replies, BOSS_B) == []
    assert [r["text"] for r in replies if r["method"] == "answerCallbackQuery"] == [B.NO_RIGHTS_TEXT]
    assert not any(sticker() in (r["text"] or "") for r in replies)


def test_nfc_without_secret(nfc_bot, monkeypatch):
    monkeypatch.setattr(B, "QR_SECRET_KEY", "")
    assert nfc_bot.texts_to(nfc_bot.send(BOSS, "/nfc"), BOSS) == [point_screen.QR_NOT_CONFIGURED_TEXT]


@pytest.mark.parametrize("user_id, shown", [(BOSS, True), (ADMIN_ID, True), (MANAGER, False), (WORKER, False)])
def test_help_mentions_nfc_for_setpoint_roles(nfc_bot, user_id, shown):
    assert ("/nfc" in nfc_bot.texts_to(nfc_bot.send(user_id, "/help"), user_id)[0]) is shown


def test_dynamic_branch_from_database(nfc_bot):
    run(db.create_branch("Branch C", code="branchc"))
    run(db.add_user(BOSS_B, "Test Boss C", "Branch C", "Boss", db.ROLE_BRANCH_ADMIN))
    run(db.add_user(WORKER_B, "Test Worker C", "Branch C", "Barista"))
    assert sticker("branchc") in nfc_bot.texts_to(nfc_bot.send(BOSS_B, "/nfc"), BOSS_B)[0]
    agree(WORKER_B)
    replies = confirm(nfc_bot, WORKER_B, sticker("branchc"))
    assert nfc_bot.texts_to(replies, WORKER_B)[0].startswith("✅ Пришёл: 09:02, филиал «Branch C»")


# --- /start nfc_… ---

def test_start_gives_webapp_button_without_marking(nfc_bot):
    replies = start(nfc_bot, WORKER, sticker())
    text = nfc_bot.texts_to(replies, WORKER)[0]
    assert "«Branch A»" in text and B.BTN_NFC_CONFIRM in text
    url = f"{WEBAPP}checkin.html?mode=nfc&code={sticker()}"
    assert keyboard(replies, WORKER) == [[{"text": B.BTN_NFC_CONFIRM, "web_app": {"url": url}}],
                                         [{"text": "❌ Отмена"}]]
    for private in (str(WORKER), "Test", "worker", "Barista"):  # в адресе ни ID, ни имени, ни роли
        assert private not in url
    assert marks(WORKER) == []


def test_start_with_bad_signature(nfc_bot):
    forged = "nfc_brancha_" + "0" * nfc.SIG_LEN
    replies = start(nfc_bot, WORKER, forged)
    assert nfc_bot.texts_to(replies, WORKER) == [B.NFC_BAD_CODE_TEXT]
    assert keyboard(replies, WORKER) is None
    replies = start(nfc_bot, WORKER, "nfc_mars_" + "0" * nfc.SIG_LEN)   # нет такого филиала
    assert nfc_bot.texts_to(replies, WORKER) == [B.NFC_BAD_CODE_TEXT]


def test_start_with_other_branch_sticker(nfc_bot):
    replies = start(nfc_bot, WORKER, sticker("branchb"))
    text = nfc_bot.texts_to(replies, WORKER)[0]
    assert "NFC-метка филиала «Branch B»" in text and "Приход не отмечен" in text
    assert keyboard(replies, WORKER) is None


def test_start_unregistered_and_pending(nfc_bot):
    text = nfc_bot.texts_to(start(nfc_bot, NEWBIE, sticker()), NEWBIE)[0]
    assert "Введите ваше ФИО" in text and B.NFC_TAP_AGAIN_TEXT in text
    assert run(db.get_user(NEWBIE)) is None
    nfc_bot.send(NEWBIE, "/cancel")
    run(db.add_user(NEWBIE, "Test Newbie", "Branch A", "Barista", status=db.USER_PENDING))
    text = nfc_bot.texts_to(start(nfc_bot, NEWBIE, sticker()), NEWBIE)[0]
    assert B.PENDING_TEXT in text and B.NFC_TAP_AGAIN_TEXT in text
    assert marks(NEWBIE) == []


def test_start_inactive(nfc_bot):
    run(db.deactivate_user(WORKER))
    assert nfc_bot.texts_to(start(nfc_bot, WORKER, sticker()), WORKER) == [B.INACTIVE_TEXT]


@pytest.mark.parametrize("setting", ["QR_SECRET_KEY", "WEBAPP_URL"])
def test_start_when_not_configured(nfc_bot, monkeypatch, setting):
    monkeypatch.setattr(B, setting, "")
    replies = start(nfc_bot, WORKER, sticker())
    assert nfc_bot.texts_to(replies, WORKER) == [B.QR_NOT_SET_TEXT]
    assert keyboard(replies, WORKER) is None


# --- мини-приложение: тот же путь, что у QR ---

def test_confirm_records_attendance_and_restores_menu(nfc_bot):
    run(db.set_branch_point("Branch A", P_LAT, P_LON, at(8, 0)))
    run(db.set_shift(WORKER, TODAY, "09:30 - 18:00"))
    agree(WORKER)
    replies = confirm(nfc_bot, WORKER, sticker())
    assert nfc_bot.texts_to(replies, WORKER) == [f"✅ Пришёл: 09:02, филиал «Branch A»\n📍 {geo.GEO_OK}"]
    assert B.BTN_MY_SCHEDULE in json.dumps(keyboard(replies, WORKER), ensure_ascii=False)
    to_boss = nfc_bot.texts_to(replies, BOSS)
    assert len(to_boss) == 1 and "Test Worker" in to_boss[0]
    row = marks(WORKER)[0]
    assert (row["branch"], row["ts"], row["geo_note"]) == ("Branch A", at(9, 2), geo.GEO_OK)


def test_far_location_is_recorded_as_questionable(nfc_bot):
    run(db.set_branch_point("Branch A", P_LAT, P_LON, at(8, 0)))
    agree(WORKER)
    replies = confirm(nfc_bot, WORKER, sticker(), lat=FAR_LAT)
    assert "⚠️ 📍 под вопросом: ~230 м от точки" in nfc_bot.texts_to(replies, WORKER)[0]
    assert "под вопросом: ~230 м от точки" in nfc_bot.texts_to(replies, BOSS)[0]
    row = marks(WORKER)[0]
    assert (row["geo_m"], row["geo_note"]) == (230, geo.GEO_FAR)


def test_sticker_has_no_time_window(nfc_bot):
    agree(WORKER)
    later = at(9, 0, day=date(2026, 10, 20))
    replies = confirm(nfc_bot, WORKER, sticker(), ts=later)
    assert nfc_bot.texts_to(replies, WORKER)[0].startswith("✅ Пришёл: 09:00")
    assert len(marks(WORKER, "2026-10-20")) == 1


def test_confirm_with_bad_or_foreign_code_is_not_recorded(nfc_bot):
    agree(WORKER)
    replies = confirm(nfc_bot, WORKER, "nfc_brancha_" + "0" * nfc.SIG_LEN)
    assert nfc_bot.texts_to(replies, WORKER) == [B.NFC_BAD_CODE_TEXT]
    replies = confirm(nfc_bot, WORKER, sticker("branchb"))
    assert "Приход не отмечен" in nfc_bot.texts_to(replies, WORKER)[0]
    assert marks(WORKER) == []


def test_consent_then_device_binding(nfc_bot):
    replies = confirm(nfc_bot, WORKER, sticker())
    assert marks(WORKER) == [] and run(db.get_device(WORKER)) is None
    assert any("✅ Согласен" in json.dumps(json.loads(r["reply_markup"]), ensure_ascii=False)
               for r in replies if r["reply_markup"])
    replies = nfc_bot.press(WORKER, f"checkin_agree:{B.CONSENT_VERSION}")
    assert any(B.BTN_NFC_CONFIRM in t for t in nfc_bot.texts_to(replies, WORKER))
    confirm(nfc_bot, WORKER, sticker())
    assert len(marks(WORKER)) == 1
    replies = confirm(nfc_bot, WORKER, sticker(), dev="d4" * 32)     # другой телефон
    assert nfc_bot.texts_to(replies, WORKER) == [B.DEVICE_REFUSED_TEXT]


def test_raw_values_and_names_are_not_stored_or_logged(nfc_bot, caplog):
    run(db.set_branch_point("Branch A", P_LAT, P_LON, at(8, 0)))
    agree(WORKER)
    lat, lon = 10.5012345, 20.2498765                                 # узнаваемые цифры
    with caplog.at_level(logging.DEBUG):
        nfc_bot.send(BOSS, "/nfc")
        start(nfc_bot, WORKER, sticker())
        replies = confirm(nfc_bot, WORKER, sticker(), lat=lat, lon=lon)
        start(nfc_bot, WORKER_B, sticker())                          # чужой филиал
    logs = "\n".join(r.getMessage() for r in caplog.records)
    bot_logs = " ".join(r.getMessage() for r in caplog.records if r.name == "bot")
    with sqlite3.connect(db.DB_FILE) as con:
        dump = "\n".join(con.iterdump())
    for raw in (DEV, "10.5012345", "20.2498765"):
        assert raw not in dump and raw not in logs and raw not in json.dumps(replies)
    assert B.uid_tag(WORKER) in bot_logs and B.uid_tag(BOSS) in bot_logs
    for private in (str(WORKER), str(BOSS), str(WORKER_B), "Test Worker", "Test Boss"):
        assert private not in bot_logs
