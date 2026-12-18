"""Мини-приложение: только выдуманные пользователи и координаты."""
import hashlib
import hmac
import json
import logging
import sqlite3

import pytest

import bot as B
import db
import geo
import qr
from conftest import run
from test_qr_checkin import at, TODAY, WORKER, SECRET

DEV = 'a1' * 32


def send(tg, dev=DEV, **extra):
    data = dict(kind='checkin', code=qr.make_link('test_bot', qr.make_payload(SECRET, 'test1', at(9, 2))),
                lat=10.5012345, lon=20.2498765, acc=7, dev=dev)
    data.update(extra)
    uid = tg._next_id()
    return tg._run({'update_id': uid, 'message': {
        'message_id': uid, 'date': at(9, 2),
        'chat': {'id': WORKER, 'type': 'private'},
        'from': {'id': WORKER, 'is_bot': False, 'first_name': 'Test'},
        'web_app_data': {'button_text': '📷 Отметиться', 'data': json.dumps(data)}}})


@pytest.fixture
def app(tg, monkeypatch):
    monkeypatch.setattr(B, 'QR_SECRET_KEY', SECRET)
    monkeypatch.setattr(B, 'BRANCH_CODES', {'Точка 1': 'test1', 'Точка 2': 'test2'})
    run(db.add_user(WORKER, 'Тест Работник', 'Точка 1', 'Тест'))
    return tg


def test_consent_required(app):
    replies = send(app)
    assert run(db.get_attendance(WORKER, TODAY)) == []
    assert any('ЧЕРНОВИК' in text for text in app.texts_to(replies, WORKER))
    assert any('✅ Согласен' in json.dumps(json.loads(r['reply_markup']), ensure_ascii=False)
               for r in replies if r['reply_markup'])


def test_device_binding_after_consent(app):
    send(app)
    app.press(WORKER, 'checkin_agree:2026-12-01')
    send(app)
    assert len(run(db.get_attendance(WORKER, TODAY))) == 1
    replies = send(app, dev='b2' * 32)
    assert any('только с телефона' in t for t in app.texts_to(replies, WORKER))


def consent(tg):
    send(tg)
    replies = tg.press(WORKER, f'checkin_agree:{B.CONSENT_VERSION}')
    assert any('отсканируйте QR ещё раз' in t for t in tg.texts_to(replies, WORKER))


@pytest.mark.parametrize('point,lat,lon,note', [
    (True, 10.5, 20.25, geo.GEO_OK),
    (False, 10.5, 20.25, geo.GEO_NO_POINT),
    (True, None, None, geo.GEO_MISSING),
    (True, 91, 0, geo.GEO_MISSING),
    (True, True, False, geo.GEO_MISSING),
    (True, 'NaN', 0, geo.GEO_MISSING),
    (True, [], {}, geo.GEO_MISSING),
])
def test_place(app, point, lat, lon, note):
    if point:
        run(db.set_branch_point('Точка 1', 10.5, 20.25, at(8, 0)))
    run(db.add_user(222, 'Тест Руководитель', 'Точка 1', 'Тест', db.ROLE_MANAGER))
    consent(app)
    replies = send(app, lat=lat, lon=lon)
    row = run(db.get_attendance(WORKER, TODAY))[0]
    assert row['geo_note'] == note
    text = app.texts_to(replies, WORKER)[0]
    manager = app.texts_to(replies, 222)[0]
    assert '📍' in text and '📍' in manager
    if note != geo.GEO_OK:
        assert '⚠️ 📍' in manager


def test_far_place_is_refused(app):
    run(db.set_branch_point('Точка 1', 10.5, 20.25, at(8, 0)))
    consent(app)
    replies = send(app, lat=10.5020684, lon=20.25)
    assert 'приход не записан' in app.texts_to(replies, WORKER)[0]
    assert run(db.get_attendance(WORKER, TODAY)) == []


def test_between_radius_and_190_is_questionable(app):
    run(db.set_branch_point('Точка 1', 10.5, 20.25, at(8, 0)))
    consent(app)
    send(app, lat=10.5013490, lon=20.25)          # ~150 м к северу
    row = run(db.get_attendance(WORKER, TODAY))[0]
    assert (row['geo_m'], row['geo_note']) == (150, geo.GEO_FAR)


def test_raw_values_absent_from_dump_logs_and_messages(app, caplog):
    run(db.set_branch_point('Точка 1', 10.5, 20.25, at(8, 0)))
    consent(app)
    with caplog.at_level(logging.DEBUG):
        replies = send(app)
    with sqlite3.connect(db.DB_FILE) as con:
        dump = '\n'.join(con.iterdump())
    logs = '\n'.join(r.getMessage() for r in caplog.records)
    messages = json.dumps(replies)
    for secret in (DEV, '10.5012345', '20.2498765'):
        assert secret not in dump and secret not in logs and secret not in messages
    device = run(db.get_device(WORKER))
    assert device['dev_hash'] == hmac.new(SECRET.encode(), DEV.encode(), hashlib.sha256).hexdigest()
    assert device['bound_at'] == at(9, 2)


@pytest.mark.parametrize('role,branch,allowed', [
    (db.ROLE_BRANCH_ADMIN, 'Точка 1', True),
    (db.ROLE_BRANCH_ADMIN, 'Точка 2', False),
    (db.ROLE_MANAGER, 'Точка 1', False),
    (db.ROLE_WORKER, 'Точка 1', False),
    (db.ROLE_SUPERADMIN, 'Точка 2', True),
])
def test_unbind_permissions(app, role, branch, allowed):
    consent(app)
    send(app)
    old = run(db.get_device(WORKER))['dev_hash']
    run(db.add_user(222, 'Тест Руководитель', branch, 'Тест', role))
    viewer, target = run(db.get_user(222)), run(db.get_user(WORKER))
    buttons = B.card_keyboard(viewer, target).to_json()
    assert ('emp_unbind:' in buttons) is allowed
    replies = app.press(222, f'emp_unbind:{WORKER}')
    assert run(db.get_device(WORKER))['dev_hash'] == ('' if allowed else old)
    assert bool(app.texts_to(replies, WORKER)) is allowed
    if allowed:
        send(app, dev='b2' * 32)
        assert run(db.get_device(WORKER))['dev_hash'] != old
        assert len(run(db.get_attendance(WORKER, TODAY))) == 1


def test_start_link_does_not_mark(app):
    replies = app.send(WORKER, '/start ' + qr.make_payload(SECRET, 'test1', at(9, 2)))
    assert app.texts_to(replies, WORKER) == [B.QR_SCAN_AGAIN_TEXT]
    assert run(db.get_attendance(WORKER, TODAY)) == []
    assert run(db.get_device(WORKER)) is None


@pytest.mark.parametrize('bad', [None, '', 'a' * 63, 'z' * 64, {}, 123])
def test_invalid_device_is_not_bound(app, bad):
    consent(app)
    send(app, dev=bad)
    assert run(db.get_device(WORKER)) is None
    assert run(db.get_attendance(WORKER, TODAY)) == []


def test_button_uses_same_directory(monkeypatch):
    monkeypatch.setattr(B, 'WEBAPP_URL', 'https://example.org/project/index.html?x=1')
    data = json.loads(B.get_main_keyboard(db.ROLE_WORKER).to_json())
    buttons = [b for row in data['keyboard'] for b in row if b['text'] == B.BTN_CHECKIN]
    assert buttons == [{'text': B.BTN_CHECKIN, 'web_app': {'url': 'https://example.org/project/checkin.html'}}]
    monkeypatch.setattr(B, 'WEBAPP_URL', '')
    assert B.BTN_CHECKIN not in B.get_main_keyboard(db.ROLE_WORKER).to_json()


def test_no_consent_no_device_and_old_version_not_accepted(app):
    send(app)
    assert run(db.get_device(WORKER)) is None
    app.press(WORKER, 'checkin_agree:old')
    assert not run(db.has_consent(WORKER, B.CONSENT_VERSION))
    send(app)
    assert run(db.get_attendance(WORKER, TODAY)) == []


def test_missing_geo_cannot_be_overwritten(app):
    consent(app)
    send(app)
    row = run(db.get_attendance(WORKER, TODAY))[0]
    assert row['geo_note'] == geo.GEO_NO_POINT
    assert not run(db.set_attendance_geo(row['id'], 0, 0, geo.GEO_OK))


@pytest.mark.parametrize('acc', [float('inf'), float('nan'), 10 ** 400, -5, True, {}])
def test_invalid_accuracy_does_not_break_checkin(app, acc):
    run(db.set_branch_point('Точка 1', 10.5, 20.25, at(8, 0)))
    consent(app)
    send(app, acc=acc, lat=10.5, lon=20.25)
    row = run(db.get_attendance(WORKER, TODAY))[0]
    assert row['geo_acc'] is None


def test_pending_cannot_consent_or_checkin(app):
    run(db.add_user(WORKER, 'Тест Работник', 'Точка 1', 'Тест', status=db.USER_PENDING))
    app.press(WORKER, f'checkin_agree:{B.CONSENT_VERSION}')
    send(app)
    assert not run(db.has_consent(WORKER, B.CONSENT_VERSION))
    assert run(db.get_attendance(WORKER, TODAY)) == []
