"""Сводка посещаемости: только выдуманные сотрудники."""
from datetime import timedelta
import json

import pytest

import bot as B
import db
import geo
import shifts
from conftest import ADMIN_ID, FIXED_TODAY, run


def day(offset):
    return (FIXED_TODAY + timedelta(days=offset)).isoformat()


@pytest.mark.parametrize('offset,shift,note,geo_note,expected', [
    (-1, '09:00 - 18:00', 'вовремя', '', (1, 1, 0, 0, 0, 0, 0)),
    (-1, '09:00 - 18:00', 'опоздание 12 мин', geo.GEO_FAR, (1, 1, 1, 12, 0, 0, 1)),
    (-1, '09:00 - 18:00', None, '', (1, 0, 0, 0, 1, 0, 0)),
    (0, '09:00 - 18:00', None, '', (1, 0, 0, 0, 0, 0, 0)),
    (1, '09:00 - 18:00', 'опоздание 9 мин', '', (0, 0, 0, 0, 0, 0, 0)),
    (-7, '09:00 - 18:00', None, '', (0, 0, 0, 0, 0, 0, 0)),
    (-1, shifts.DAY_OFF, None, '', (0, 0, 0, 0, 0, 0, 0)),
    (-1, shifts.DAY_OFF, 'вне графика', geo.GEO_MISSING, (0, 0, 0, 0, 0, 1, 1)),
])
def test_calculate(offset, shift, note, geo_note, expected):
    from attendance_report import calculate_attendance
    schedules = [{'user_id': 222, 'date_str': day(offset), 'shift_time': shift}]
    marks = [] if note is None else [{'user_id': 222, 'date_str': day(offset), 'note': note, 'geo_note': geo_note}]
    result = calculate_attendance([{'telegram_id': 222, 'full_name': 'Тест Работник'}], schedules, marks, FIXED_TODAY)
    assert tuple(result[0][key] for key in ('scheduled', 'arrived', 'late', 'late_minutes', 'missed', 'unscheduled', 'questionable')) == expected


def test_sum_minutes():
    from attendance_report import calculate_attendance
    marks = [{'user_id': 222, 'date_str': day(i), 'note': f'опоздание {n} мин', 'geo_note': ''} for i, n in [(-1, 12), (-2, 7)]]
    result = calculate_attendance([{'telegram_id': 222, 'full_name': 'Тест Работник'}], [], marks, FIXED_TODAY)[0]
    assert (result['late'], result['late_minutes']) == (2, 19)


@pytest.mark.parametrize('role', [db.ROLE_MANAGER, db.ROLE_BRANCH_ADMIN])
def test_management(tg, monkeypatch, role):
    monkeypatch.setattr(B, 'BRANCHES', ['Точка 1', 'Точка 2'])
    run(db.add_user(333, 'Тест Руководитель', 'Точка 1', 'Тест', role))
    run(db.add_user(222, '<b>Тест Работник</b>', 'Точка 1', 'Тест'))
    run(db.add_user(444, 'Тест Скрытый', 'Точка 1', 'Тест', status=db.USER_INACTIVE))
    run(db.add_user(555, 'Тест Чужой', 'Точка 2', 'Тест'))
    run(db.set_shift(222, day(-1), '09:00 - 18:00'))
    run(db.add_attendance(222, 'Точка 1', 123, day(-1), 'опоздание 12 мин'))
    text = '\n'.join(tg.texts_to(tg.send(333, '📊 Посещаемость'), 333))
    assert '&lt;b&gt;Тест Работник&lt;/b&gt;' in text
    assert 'Тест Скрытый' not in text and 'Тест Чужой' not in text
    assert 'по графику 1 · пришёл 1 · опоздания 1 (12 мин)' in text
    assert 'Итого' in text
    assert '📊 Посещаемость' in str(json.loads(B.get_main_keyboard(role).to_json()))
    assert 'Посещаемость' in '\n'.join(tg.texts_to(tg.send(333, '/help'), 333))
    replies = tg.press(333, 'pick_branch:attendance:Точка 2')
    assert any(r['text'] == B.NO_RIGHTS_TEXT for r in replies)


def test_admin_and_worker(tg, monkeypatch):
    monkeypatch.setattr(B, 'BRANCHES', ['Точка 1'])
    run(db.add_user(222, 'Тест Работник', 'Точка 1', 'Тест'))
    replies = tg.send(ADMIN_ID, '📊 Посещаемость')
    assert any('pick_branch:attendance:Точка 1' in json.dumps(json.loads(r['reply_markup']), ensure_ascii=False) for r in replies if r['reply_markup'])
    assert 'Тест Работник' in '\n'.join(tg.texts_to(tg.press(ADMIN_ID, 'pick_branch:attendance:Точка 1'), ADMIN_ID))
    assert '📊 Посещаемость' not in str(json.loads(B.get_main_keyboard(db.ROLE_WORKER).to_json()))
    assert any('Недостаточно прав' in t for t in tg.texts_to(tg.send(222, '📊 Посещаемость'), 222))
    assert any(r['text'] == B.NO_RIGHTS_TEXT for r in tg.press(222, 'pick_branch:attendance:Точка 1'))


def test_data_queries_and_period(tg, monkeypatch):
    from contextlib import asynccontextmanager
    statements = []
    original = db._connect

    @asynccontextmanager
    async def traced():
        async with original() as connection:
            await connection.set_trace_callback(statements.append)
            yield connection

    run(db.add_user(222, 'Тест Работник', 'Точка 1', 'Тест'))
    for offset in (-7, -6, 0, 1):
        run(db.set_shift(222, day(offset), '09:00 - 18:00'))
        run(db.add_attendance(222, 'Точка 1', 100 + offset, day(offset), 'вовремя'))
    monkeypatch.setattr(db, '_connect', traced)
    users, schedules, marks = run(db.get_branch_attendance_report_data('Точка 1', day(-6), day(0)))
    assert len(users) == 1
    assert {s['date_str'] for s in schedules} == {day(-6), day(0)}
    assert {a['date_str'] for a in marks} == {day(-6), day(0)}
    assert len([s for s in statements if s.lstrip().upper().startswith('SELECT')]) == 3


def test_empty_and_long_report(tg, monkeypatch):
    run(B.show_attendance_report(ADMIN_ID, 'Точка 1'))
    assert 'Активных сотрудников нет' in tg.sent[-1]['text']
    for uid in range(1000, 1030):
        run(db.add_user(uid, f'Тест Работник {uid}', 'Точка 1', 'Тест'))
    before = len(tg.sent)
    run(B.show_attendance_report(ADMIN_ID, 'Точка 1'))
    messages = [r['text'] for r in tg.sent[before:] if r['method'] == 'sendMessage']
    assert len(messages) > 1
    assert all(len(text) <= B.MAX_MESSAGE_LEN for text in messages)
    assert 'Итого' in messages[-1]
