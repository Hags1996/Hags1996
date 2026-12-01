"""Чистый расчёт посещаемости за семь календарных дней, включая сегодня."""
import re
from datetime import timedelta

from shifts import DAY_OFF

METRICS = ('scheduled', 'arrived', 'late', 'late_minutes', 'missed', 'unscheduled', 'questionable')


def calculate_attendance(employees, schedules, attendance, today):
    """Вход — строки/словари БД; выход — показатели текущих активных сотрудников.

    Приход и пропуск считаются по уникальным дням. Пометки — по записям.
    Сегодня без отметки ещё не пропуск. Входные коллекции не изменяются.
    """
    start, end = (today - timedelta(days=6)).isoformat(), today.isoformat()
    result = {u['telegram_id']: dict(full_name=u['full_name'], **dict.fromkeys(METRICS, 0)) for u in employees}
    working = {uid: set() for uid in result}
    arrived = {uid: set() for uid in result}
    for row in schedules:
        uid, day = row['user_id'], row['date_str']
        if uid in result and start <= day <= end and row['shift_time'] != DAY_OFF:
            working[uid].add(day)
    for row in attendance:
        uid, day = row['user_id'], row['date_str']
        if uid not in result or not start <= day <= end:
            continue
        arrived[uid].add(day)
        stats = result[uid]
        note = row['note'] or ''
        late = re.fullmatch(r'опоздание (\d+) мин', note)
        if late:
            stats['late'] += 1
            stats['late_minutes'] += int(late[1])
        stats['unscheduled'] += note == 'вне графика'
        stats['questionable'] += (row['geo_note'] or '').startswith('под вопросом')
    for uid, stats in result.items():
        stats['scheduled'] = len(working[uid])
        stats['arrived'] = len(working[uid] & arrived[uid])
        stats['missed'] = len({day for day in working[uid] - arrived[uid] if day < end})
    return list(result.values())
