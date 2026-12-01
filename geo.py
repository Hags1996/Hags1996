"""Проверка «на месте или нет» при QR-отметке. Только стандартная библиотека, без сети.

Координаты сотрудника сюда приходят, но наружу уходит только расстояние до точки:
ни база, ни логи, ни сообщения координат сотрудника не получают.
"""
import math

POINT_RADIUS_M = 50          # «на месте» — не дальше 50 м от точки филиала…
MAX_ACCURACY_M = 100         # …плюс погрешность телефона, но учитываем её не больше 100 м
GEO_WINDOW_SECONDS = 60      # геопозицию ждём 1 минуту после отметки (решение владельца)

EARTH_RADIUS_M = 6_371_000   # средний радиус Земли


def distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Расстояние между двумя точками по поверхности Земли в метрах (формула гаверсинуса)."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(h)))


def is_on_place(dist_m: float, accuracy_m: float | None) -> bool:
    """На месте: расстояние ≤ POINT_RADIUS_M + погрешность (не больше MAX_ACCURACY_M).
    Погрешность не прислали — считаем нулевой."""
    accuracy = min(max(accuracy_m or 0.0, 0.0), MAX_ACCURACY_M)
    return dist_m <= POINT_RADIUS_M + accuracy


def valid_point(lat, lon) -> bool:
    """Широта −90…90, долгота −180…180 (поддельный клиент мог прислать что угодно)."""
    try:
        return -90 <= float(lat) <= 90 and -180 <= float(lon) <= 180
    except (TypeError, ValueError):
        return False
