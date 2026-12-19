"""Проверка «на месте или нет» при отметке прихода. Только стандартная библиотека, без сети.

Координаты сотрудника сюда приходят, но наружу уходит только расстояние до точки филиала
и пометка: ни база, ни логи, ни сообщения координат сотрудника не получают.
Как геопозиция сотрудника попадёт в бота (мини-приложение и т. п.) — решается отдельно.
"""
import math

POINT_RADIUS_M = 90          # «на месте» — не дальше 90 м от точки филиала…
MAX_ACCURACY_M = 100         # …плюс погрешность телефона, но учитываем её не больше 100 м (допущение)
REFUSE_RADIUS_M = POINT_RADIUS_M + MAX_ACCURACY_M   # дальше 190 м приход не записывается (урок 18.12)

EARTH_RADIUS_M = 6_371_000   # средний радиус Земли

# Значения attendance.geo_note (миграция 4). '' — место не проверялось (в т. ч. старые отметки).
GEO_OK = "на месте"
GEO_FAR = "под вопросом: далеко"
GEO_NO_POINT = "точка не настроена"
GEO_MISSING = "под вопросом: нет геопозиции"


def distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Расстояние между двумя точками по поверхности Земли в метрах (формула гаверсинуса)."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(h)))


def is_on_place(dist_m: float, accuracy_m: float | None) -> bool:
    """На месте: расстояние ≤ POINT_RADIUS_M + погрешность (не больше MAX_ACCURACY_M).
    Погрешность не прислали (или она отрицательная) — считаем нулевой."""
    accuracy = min(max(accuracy_m or 0.0, 0.0), MAX_ACCURACY_M)
    return dist_m <= POINT_RADIUS_M + accuracy


def assess(point_lat: float, point_lon: float, lat: float, lon: float,
           accuracy_m: float | None) -> tuple[int, int | None, str]:
    """Оценка места сотрудника относительно точки филиала → (geo_m, geo_acc, geo_note):
    расстояние и погрешность в целых метрах и пометка GEO_OK / GEO_FAR.
    Координаты сотрудника в результат не попадают — только это и сохраняется."""
    dist = distance_m(point_lat, point_lon, lat, lon)
    note = GEO_OK if is_on_place(dist, accuracy_m) else GEO_FAR
    return round(dist), (round(accuracy_m) if accuracy_m is not None else None), note


def valid_point(lat, lon) -> bool:
    """Широта −90…90, долгота −180…180 (поддельный клиент мог прислать что угодно)."""
    try:
        return -90 <= float(lat) <= 90 and -180 <= float(lon) <= 180
    except (TypeError, ValueError):
        return False
