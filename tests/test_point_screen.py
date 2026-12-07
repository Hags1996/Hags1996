"""Экран точки: привязка по одноразовой ссылке /screen, показ меняющегося QR (PNG),
права доступа, замена, отвязка, обработка ошибок Telegram и обезличивание логов.
Все данные выдуманные; время и ожидания подменены — реальных 15 с тесты не ждут.
"""
import asyncio
import json
import logging
import re
import sqlite3
from types import SimpleNamespace

import pytest
from telebot import asyncio_helper, types
from telebot.asyncio_helper import ApiTelegramException
from telebot.asyncio_storage import StateMemoryStorage

import bot as B
import db
import point_screen as PS
import qr
from conftest import ADMIN_ID, register, run

SECRET = "test-screen-secret-not-real"
BOT_NAME = "smena_test_bot"
WORKER = 910000001
MANAGER = 910000002
BOSS_ABAYA = 910000003
BOSS_GAGARINA = 910000004
SCREEN1 = 910000101
SCREEN2 = 910000102
BASE_TS = 1_791_200_000  # выдуманное unix-время


class RichTelegram:
    """Поддельный Telegram API с записью params, files (PNG) и возможностью вброса ошибок."""

    def __init__(self):
        self.calls = []
        self._update_id = 0
        self._msg_id = 100
        self.edit_errors = []  # очередь исключений для editMessageMedia

    async def request(self, token, url, method="get", params=None, files=None, **kwargs):
        params = dict(params or {})
        raw_files = {}
        if files:
            for k, f in files.items():
                if isinstance(f, types.InputFile):
                    pos = f.file.tell()
                    f.file.seek(0)
                    raw_files[k] = f.file.read()
                    f.file.seek(pos)
                elif isinstance(f, bytes):
                    raw_files[k] = f
                else:
                    raw_files[k] = repr(f)
        self.calls.append({
            "method": url,
            "chat_id": params.get("chat_id"),
            "text": params.get("text", ""),
            "caption": params.get("caption", ""),
            "protect_content": params.get("protect_content"),
            "reply_markup": params.get("reply_markup"),
            "message_id": params.get("message_id"),
            "params": params,
            "files": raw_files,
        })
        if url == "editMessageMedia" and self.edit_errors:
            err = self.edit_errors.pop(0)
            if err is not None:
                raise err
        if url.startswith("send") or url.startswith("edit"):
            self._msg_id += 1
            return {"message_id": self._msg_id, "date": BASE_TS, "chat": {"id": 1, "type": "private"}}
        return True

    def _next_id(self):
        self._update_id += 1
        return self._update_id

    def make_message_update(self, user_id, text):
        uid = self._next_id()
        message = {
            "message_id": uid, "date": BASE_TS, "text": text,
            "chat": {"id": user_id, "type": "private"},
            "from": {"id": user_id, "is_bot": False, "first_name": "Test"},
        }
        if text.startswith("/"):
            message["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
        return types.Update.de_json(json.dumps({"update_id": uid, "message": message}))

    def make_callback_update(self, user_id, data):
        uid = self._next_id()
        return types.Update.de_json(json.dumps({"update_id": uid, "callback_query": {
            "id": str(uid), "chat_instance": "x", "data": data,
            "from": {"id": user_id, "is_bot": False, "first_name": "Test"},
            "message": {
                "message_id": 1, "date": BASE_TS, "text": "...",
                "chat": {"id": user_id, "type": "private"},
                "from": {"id": 1, "is_bot": True, "first_name": "bot"},
            },
        }}))

    async def asend(self, user_id, text):
        before = len(self.calls)
        await B.bot.process_new_updates([self.make_message_update(user_id, text)])
        return self.calls[before:]

    async def apress(self, user_id, data):
        before = len(self.calls)
        await B.bot.process_new_updates([self.make_callback_update(user_id, data)])
        return self.calls[before:]

    def send(self, user_id, text):
        return run(self.asend(user_id, text))

    def press(self, user_id, data):
        return run(self.apress(user_id, data))

    def texts_to(self, calls, chat_id):
        return [c["text"] for c in calls if str(c["chat_id"]) == str(chat_id) and c["method"] == "sendMessage"]

    def answers(self, calls):
        return [c["text"] for c in calls if c["method"] == "answerCallbackQuery"]


@pytest.fixture
def clock(monkeypatch):
    state = {"t": float(BASE_TS)}
    monkeypatch.setattr(PS, "_now", lambda: state["t"])
    return state


@pytest.fixture
def rtg(monkeypatch, clock):
    B.bot.current_states = StateMemoryStorage()
    monkeypatch.setattr(B, "QR_SECRET_KEY", SECRET)
    monkeypatch.setattr(B, "_bot_username", None)

    async def fake_get_me():
        return SimpleNamespace(username=BOT_NAME)

    monkeypatch.setattr(B.bot, "get_me", fake_get_me)
    fake = RichTelegram()
    monkeypatch.setattr(asyncio_helper, "_process_request", fake.request)
    run(db.init_db(ADMIN_ID))
    yield fake
    PS.stop_all_tasks()


@pytest.fixture
def staff(rtg):
    """Работник, Менеджер, Управляющие двух филиалов (все выдуманные)."""
    register(rtg, WORKER, name="Тест Работник", branch="Абая")
    register(rtg, MANAGER, name="Тест Менеджер", branch="Абая", position="Менеджер")
    register(rtg, BOSS_ABAYA, name="Тест Управляющий Абая", branch="Абая", position="Управляющий")
    register(rtg, BOSS_GAGARINA, name="Тест Управляющий Гагарина", branch="Гагарина", position="Управляющий")
    run(db.update_user_role(MANAGER, db.ROLE_MANAGER))
    run(db.update_user_role(BOSS_ABAYA, db.ROLE_BRANCH_ADMIN))
    run(db.update_user_role(BOSS_GAGARINA, db.ROLE_BRANCH_ADMIN))
    return rtg


def extract_screen_token(text: str) -> str:
    m = re.search(rf"https://t\.me/{BOT_NAME}\?start=scr_([A-Za-z0-9_-]+)", text)
    assert m, f"Ссылка привязки не найдена в тексте: {text}"
    return m.group(1)


def inline_callbacks(call_record) -> list[str]:
    rm = call_record.get("reply_markup")
    if not rm:
        return []
    data = json.loads(rm) if isinstance(rm, str) else rm
    return [btn["callback_data"] for row in data.get("inline_keyboard", []) for btn in row]


def reply_button_texts(call_record) -> list[str]:
    rm = call_record.get("reply_markup")
    if not rm:
        return []
    data = json.loads(rm) if isinstance(rm, str) else rm
    return [btn["text"] for row in data.get("keyboard", []) for btn in row]


# --- QR PNG и формат ссылки ---

def test_qr_png_signature_and_link_matches_qr_module():
    link = PS.build_qr_link(BOT_NAME, SECRET, "abaya", BASE_TS)
    expected = qr.make_link(BOT_NAME, qr.make_payload(SECRET, "abaya", BASE_TS))
    assert link == expected
    png = PS.render_qr_png(link)
    assert isinstance(png, bytes)
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    assert len(png) > 100


# --- права /screen и /help ---

def test_screen_rights_by_role(staff):
    # Работник и Менеджер — отказ и на команду, и на подделанные кнопки
    for uid in (WORKER, MANAGER):
        assert staff.texts_to(staff.send(uid, "/screen"), uid) == [PS.NO_RIGHTS_TEXT]
        res_branch = staff.press(uid, "screen_branch:abaya")
        assert staff.texts_to(res_branch, uid) == []
        assert B.NO_RIGHTS_TEXT in staff.answers(res_branch)
        res_off = staff.press(uid, "screen_off:abaya")
        assert B.NO_RIGHTS_TEXT in staff.answers(res_off)
        assert "/screen" not in staff.texts_to(staff.send(uid, "/help"), uid)[0]

    # Управляющий «Абая» получает ссылку только для своего филиала, на чужой — отказ
    assert "/screen" in staff.texts_to(staff.send(BOSS_ABAYA, "/help"), BOSS_ABAYA)[0]
    replies = staff.send(BOSS_ABAYA, "/screen")
    text = staff.texts_to(replies, BOSS_ABAYA)[0]
    assert "«Абая»" in text
    assert extract_screen_token(text)

    res_foreign = staff.press(BOSS_ABAYA, "screen_branch:gagarina")
    assert staff.texts_to(res_foreign, BOSS_ABAYA) == []
    assert B.NO_RIGHTS_TEXT in staff.answers(res_foreign)

    res_foreign_off = staff.press(BOSS_ABAYA, "screen_off:gagarina")
    assert B.NO_RIGHTS_TEXT in staff.answers(res_foreign_off)

    # Администратор — выбор филиала кнопками, доступ к любому
    assert "/screen" in staff.texts_to(staff.send(ADMIN_ID, "/help"), ADMIN_ID)[0]
    admin_replies = staff.send(ADMIN_ID, "/screen")
    assert inline_callbacks(admin_replies[0]) == ["screen_branch:gagarina", "screen_branch:abaya", "cancel_action"]
    for code, title in (("gagarina", "Гагарина"), ("abaya", "Абая")):
        picked = staff.press(ADMIN_ID, f"screen_branch:{code}")
        msg = staff.texts_to(picked, ADMIN_ID)[0]
        assert f"«{title}»" in msg
        assert extract_screen_token(msg)


def test_secret_not_set_disables_screen(staff, monkeypatch):
    monkeypatch.setattr(B, "QR_SECRET_KEY", "")
    for uid in (BOSS_ABAYA, ADMIN_ID):
        assert "Отметка не настроена" in staff.texts_to(staff.send(uid, "/screen"), uid)[0]

    # Даже при /start scr_… без секрета регистрации нет
    replies = staff.send(SCREEN1, "/start scr_some_token_value_12345")
    assert "Отметка не настроена" in staff.texts_to(replies, SCREEN1)[0]
    assert run(db.get_user(SCREEN1)) is None

    # Уже привязанный экран при отсутствии QR_SECRET_KEY не запускает показ
    monkeypatch.setattr(B, "QR_SECRET_KEY", SECRET)
    tok = extract_screen_token(staff.texts_to(staff.send(BOSS_ABAYA, "/screen"), BOSS_ABAYA)[0])
    staff.send(SCREEN1, f"/start scr_{tok}")
    monkeypatch.setattr(B, "QR_SECRET_KEY", "")
    show_res = staff.send(SCREEN1, PS.BTN_SHOW_QR)
    assert "Отметка не настроена" in staff.texts_to(show_res, SCREEN1)[0]
    assert not PS.is_displaying(SCREEN1)


# --- одноразовость, срок токена, хранение в БД ---

def test_bind_token_one_time_and_not_stored_in_plaintext(staff):
    text = staff.texts_to(staff.send(BOSS_ABAYA, "/screen"), BOSS_ABAYA)[0]
    token = extract_screen_token(text)

    # В базе нет ни сырого токена, ни секрета
    con = sqlite3.connect(db.DB_FILE)
    rows = con.execute("SELECT key, value FROM system_settings").fetchall()
    con.close()
    dump = " ".join(f"{k}={v}" for k, v in rows)
    assert token not in dump
    assert SECRET not in dump
    assert any(k.startswith(PS.TOKEN_KEY_PREFIX) and v.startswith("abaya:") for k, v in rows)

    # Первое открытие привязывает экран
    replies = staff.send(SCREEN1, f"/start scr_{token}")
    assert "подключён" in staff.texts_to(replies, SCREEN1)[0]
    assert set(reply_button_texts(replies[0])) == {PS.BTN_SHOW_QR, PS.BTN_STOP_QR}
    assert run(PS.get_branch_screen("abaya")) == SCREEN1
    assert run(db.get_user(SCREEN1)) is None  # НЕ зарегистрирован сотрудником

    # Повторное открытие той же ссылки — отказ, экран не меняется
    replies2 = staff.send(SCREEN2, f"/start scr_{token}")
    assert staff.texts_to(replies2, SCREEN2) == [PS.BAD_TOKEN_TEXT]
    assert run(PS.get_branch_screen("abaya")) == SCREEN1
    assert run(db.get_user(SCREEN2)) is None


def test_bind_token_expiry(staff, clock):
    # Токен ровно на границе 10 минут — ещё действует
    token_ok = extract_screen_token(staff.texts_to(staff.send(BOSS_ABAYA, "/screen"), BOSS_ABAYA)[0])
    clock["t"] += PS.TOKEN_TTL_SECONDS
    replies_ok = staff.send(SCREEN1, f"/start scr_{token_ok}")
    assert "подключён" in staff.texts_to(replies_ok, SCREEN1)[0]

    # Токен через 10 мин + 1 с — просрочен
    token_exp = extract_screen_token(staff.texts_to(staff.send(BOSS_GAGARINA, "/screen"), BOSS_GAGARINA)[0])
    clock["t"] += PS.TOKEN_TTL_SECONDS + 1
    replies_exp = staff.send(SCREEN2, f"/start scr_{token_exp}")
    assert staff.texts_to(replies_exp, SCREEN2) == [PS.BAD_TOKEN_TEXT]
    assert run(PS.get_branch_screen("gagarina")) is None
    assert run(db.get_user(SCREEN2)) is None


def test_screen_account_never_registers_or_gets_employee_menu(staff):
    token = extract_screen_token(staff.texts_to(staff.send(BOSS_ABAYA, "/screen"), BOSS_ABAYA)[0])
    staff.send(SCREEN1, f"/start scr_{token}")

    # Сотрудник случайно нажал ссылку — отказ, но токен не сгорает
    token2 = extract_screen_token(staff.texts_to(staff.send(BOSS_GAGARINA, "/screen"), BOSS_GAGARINA)[0])
    emp_try = staff.send(WORKER, f"/start scr_{token2}")
    assert staff.texts_to(emp_try, WORKER) == [PS.ALREADY_EMPLOYEE_TEXT]
    assert run(PS.get_branch_screen("gagarina")) is None
    # Тот же токен успешно привязывает рабочий телефон
    assert "подключён" in staff.texts_to(staff.send(SCREEN2, f"/start scr_{token2}"), SCREEN2)[0]

    # На экране /start, /help, /cancel и кнопка сотрудника не дают меню сотрудника и не запускают регистрацию
    for text in ("/start", "/help", "/cancel", B.BTN_MY_SCHEDULE, "привет"):
        replies = staff.send(SCREEN1, text)
        assert replies, f"Нет ответа на {text}"
        msg = replies[0]
        assert "Введите ваше ФИО" not in msg["text"]
        btns = reply_button_texts(msg)
        assert B.BTN_MY_SCHEDULE not in btns
        assert PS.BTN_SHOW_QR in btns and PS.BTN_STOP_QR in btns
    assert run(db.get_user(SCREEN1)) is None


# --- замена и отвязка экрана ---

def test_replace_screen_notifies_old_and_stops_its_task(staff, clock, monkeypatch):
    async def scenario():
        async def parked_sleep(_sec):
            await asyncio.Future()  # висит до отмены

        monkeypatch.setattr(PS, "_sleep", parked_sleep)

        t1 = extract_screen_token(staff.texts_to(await staff.asend(BOSS_ABAYA, "/screen"), BOSS_ABAYA)[0])
        await staff.asend(SCREEN1, f"/start scr_{t1}")
        await staff.asend(SCREEN1, PS.BTN_SHOW_QR)
        assert PS.is_displaying(SCREEN1)

        # Новая привязка заменяет SCREEN1 на SCREEN2
        t2 = extract_screen_token(staff.texts_to(await staff.asend(BOSS_ABAYA, "/screen"), BOSS_ABAYA)[0])
        replies = await staff.asend(SCREEN2, f"/start scr_{t2}")

        assert await PS.get_branch_screen("abaya") == SCREEN2
        assert not PS.is_displaying(SCREEN1)
        old_msgs = staff.texts_to(replies, SCREEN1)
        assert len(old_msgs) == 1 and "экран отключён" in old_msgs[0].lower()
        assert "подключён" in staff.texts_to(replies, SCREEN2)[0]

        # Прежний экран больше не может запустить показ
        retry = await staff.asend(SCREEN1, PS.BTN_SHOW_QR)
        assert staff.texts_to(retry, SCREEN1) == [PS.SCREEN_DISCONNECTED_TEXT]
        assert not PS.is_displaying(SCREEN1)

    run(scenario())


def test_unbind_screen_stops_task_and_revokes_tokens(staff, monkeypatch):
    async def scenario():
        async def parked_sleep(_sec):
            await asyncio.Future()

        monkeypatch.setattr(PS, "_sleep", parked_sleep)

        t1 = extract_screen_token(staff.texts_to(await staff.asend(BOSS_ABAYA, "/screen"), BOSS_ABAYA)[0])
        await staff.asend(SCREEN1, f"/start scr_{t1}")
        await staff.asend(SCREEN1, PS.BTN_SHOW_QR)
        assert PS.is_displaying(SCREEN1)

        # /screen теперь показывает кнопку «🔌 Отключить экран»
        panel = await staff.asend(BOSS_ABAYA, "/screen")
        unused_token = extract_screen_token(staff.texts_to(panel, BOSS_ABAYA)[0])
        assert "screen_off:abaya" in inline_callbacks(panel[0])

        # Чужой управляющий отвязать не может
        denied = await staff.apress(BOSS_GAGARINA, "screen_off:abaya")
        assert B.NO_RIGHTS_TEXT in staff.answers(denied)
        assert await PS.get_branch_screen("abaya") == SCREEN1

        # Свой управляющий отвязывает
        off_res = await staff.apress(BOSS_ABAYA, "screen_off:abaya")
        assert await PS.get_branch_screen("abaya") is None
        assert not PS.is_displaying(SCREEN1)
        assert staff.texts_to(off_res, SCREEN1) == [PS.SCREEN_DISCONNECTED_TEXT]
        assert any("отключён" in t for t in staff.texts_to(off_res, BOSS_ABAYA))

        # Неиспользованная ссылка филиала тоже погашена
        stale = await staff.asend(SCREEN2, f"/start scr_{unused_token}")
        assert staff.texts_to(stale, SCREEN2) == [PS.BAD_TOKEN_TEXT]

    run(scenario())


# --- показ QR, одна задача, Стоп, 12 часов, содержимое QR ---

def test_show_qr_single_task_updates_every_15s_and_stop(staff, clock, monkeypatch):
    encoded_links = []
    real_render = PS.render_qr_png

    def spy_render(data: str) -> bytes:
        encoded_links.append(data)
        return real_render(data)

    monkeypatch.setattr(PS, "render_qr_png", spy_render)

    async def scenario():
        tick_gate = asyncio.Event()
        slept_ready = asyncio.Event()
        slept = []

        async def controlled_sleep(sec):
            slept.append(sec)
            slept_ready.set()
            await tick_gate.wait()
            tick_gate.clear()
            clock["t"] += sec

        monkeypatch.setattr(PS, "_sleep", controlled_sleep)

        t1 = extract_screen_token(staff.texts_to(await staff.asend(BOSS_ABAYA, "/screen"), BOSS_ABAYA)[0])
        await staff.asend(SCREEN1, f"/start scr_{t1}")

        # Первое нажатие «Показать QR»
        first_calls = await staff.asend(SCREEN1, PS.BTN_SHOW_QR)
        photo_calls = [c for c in first_calls if c["method"] == "sendPhoto"]
        assert len(photo_calls) == 1
        p = photo_calls[0]
        assert p["protect_content"] is True
        assert "«Абая»" in p["caption"] and "Обновляется каждые 15 секунд" in p["caption"]
        assert p["files"]["photo"].startswith(b"\x89PNG\r\n\x1a\n")
        assert encoded_links[-1] == qr.make_link(BOT_NAME, qr.make_payload(SECRET, "abaya", BASE_TS))

        task1 = PS._active_tasks[SCREEN1]

        # Повторное нажатие «Показать QR» НЕ создаёт вторую задачу и не шлёт второе фото
        second_calls = await staff.asend(SCREEN1, PS.BTN_SHOW_QR)
        assert [c for c in second_calls if c["method"] == "sendPhoto"] == []
        assert PS._active_tasks[SCREEN1] is task1
        assert any("уже показывается" in t for t in staff.texts_to(second_calls, SCREEN1))

        # Два тика по 15 секунд -> два editMessageMedia с новым содержимым
        await asyncio.wait_for(slept_ready.wait(), timeout=2)
        for step in (1, 2):
            before = len(staff.calls)
            slept_ready.clear()
            tick_gate.set()
            await asyncio.wait_for(slept_ready.wait(), timeout=2)
            edits = [c for c in staff.calls[before:] if c["method"] == "editMessageMedia"]
            assert len(edits) == 1
            png_bytes = next(iter(edits[0]["files"].values()))
            assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
            expected_ts = BASE_TS + step * 15
            assert encoded_links[-1] == qr.make_link(BOT_NAME, qr.make_payload(SECRET, "abaya", expected_ts))

        assert slept[:2] == [15, 15]

        # «Стоп» останавливает задачу
        stop_calls = await staff.asend(SCREEN1, PS.BTN_STOP_QR)
        await asyncio.sleep(0)
        assert task1.cancelled() or task1.done()
        assert not PS.is_displaying(SCREEN1)
        assert staff.texts_to(stop_calls, SCREEN1) == [PS.DISPLAY_STOPPED_TEXT]

    run(scenario())


def test_show_qr_stops_after_12_hours(staff, clock, monkeypatch):
    async def scenario():
        async def fast_sleep(sec):
            # Мгновенно перематываем на 12 часов на первом же тике
            clock["t"] += PS.MAX_DISPLAY_SECONDS
            await asyncio.sleep(0)

        monkeypatch.setattr(PS, "_sleep", fast_sleep)

        t1 = extract_screen_token(staff.texts_to(await staff.asend(BOSS_ABAYA, "/screen"), BOSS_ABAYA)[0])
        await staff.asend(SCREEN1, f"/start scr_{t1}")
        await staff.asend(SCREEN1, PS.BTN_SHOW_QR)
        task = PS._active_tasks.get(SCREEN1)
        if task is not None:
            await task

        assert not PS.is_displaying(SCREEN1)
        assert PS.DISPLAY_STOPPED_TEXT in staff.texts_to(staff.calls, SCREEN1)

    run(scenario())


# --- ошибки Telegram при editMessageMedia ---

def _tg_err(code: int, description: str, retry_after: int | None = None) -> ApiTelegramException:
    payload = {"ok": False, "error_code": code, "description": description}
    if retry_after is not None:
        payload["parameters"] = {"retry_after": retry_after}
    return ApiTelegramException("editMessageMedia", SimpleNamespace(status_code=code, text=description), payload)


def test_edit_errors_handled_without_crashing(staff, clock, monkeypatch, caplog):
    async def scenario():
        slept = []

        async def step_sleep(sec):
            slept.append(sec)
            clock["t"] += sec
            await asyncio.sleep(0)

        monkeypatch.setattr(PS, "_sleep", step_sleep)

        # 1) message is not modified -> продолжает
        # 2) 429 retry_after=25 -> ждёт 25 с и продолжает
        # 3) None (успешное обновление)
        # 4) message to edit not found -> останавливает с понятным сообщением
        staff.edit_errors = [
            _tg_err(400, "Bad Request: message is not modified"),
            _tg_err(429, "Too Many Requests: retry after 25", retry_after=25),
            None,
            _tg_err(400, "Bad Request: message to edit not found"),
        ]

        t1 = extract_screen_token(staff.texts_to(await staff.asend(BOSS_ABAYA, "/screen"), BOSS_ABAYA)[0])
        await staff.asend(SCREEN1, f"/start scr_{t1}")

        with caplog.at_level(logging.WARNING, logger="point_screen"):
            await staff.asend(SCREEN1, PS.BTN_SHOW_QR)
            task = PS._active_tasks.get(SCREEN1)
            if task is not None:
                await task  # задача завершается штатно, без необработанного исключения

        assert not PS.is_displaying(SCREEN1)
        assert 25 in slept
        assert len([c for c in staff.calls if c["method"] == "editMessageMedia"]) == 4
        assert any("удалено" in t and PS.BTN_SHOW_QR in t for t in staff.texts_to(staff.calls, SCREEN1))

        warnings = " ".join(r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)
        assert B.uid_tag(SCREEN1) in warnings
        assert "abaya" in warnings
        assert str(SCREEN1) not in warnings

    run(scenario())


# --- обезличивание логов ---

def test_logs_never_contain_tokens_secret_or_raw_ids(staff, caplog):
    with caplog.at_level(logging.DEBUG):
        text = staff.texts_to(staff.send(BOSS_ABAYA, "/screen"), BOSS_ABAYA)[0]
        token = extract_screen_token(text)
        staff.send(SCREEN1, f"/start scr_{token}")
        staff.send(SCREEN1, "/start scr_invalid_token_1234567890")
        panel = staff.send(BOSS_ABAYA, "/screen")
        token2 = extract_screen_token(staff.texts_to(panel, BOSS_ABAYA)[0])
        staff.send(SCREEN2, f"/start scr_{token2}")
        staff.press(BOSS_ABAYA, "screen_off:abaya")

    logs = " ".join(r.getMessage() for r in caplog.records if r.name in ("bot", "point_screen"))
    assert B.uid_tag(BOSS_ABAYA) in logs
    assert B.uid_tag(SCREEN1) in logs
    assert "abaya" in logs
    for forbidden in (
        token, token2, SECRET,
        str(BOSS_ABAYA), str(SCREEN1), str(SCREEN2),
        "Тест Управляющий", "invalid_token_1234567890",
    ):
        assert forbidden not in logs
