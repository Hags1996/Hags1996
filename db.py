"""Работа с базой данных SQLite (aiosqlite). Весь SQL бота живёт здесь."""
import asyncio
import logging
import os
import sqlite3
from datetime import date
from pathlib import Path

import aiosqlite

import shifts
from shifts import parse_date_nearest

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent


def _resolve_db_file(value: str | None) -> str:
    """Путь к базе. Относительный путь (и путь по умолчанию) — от папки с db.py,
    а не от текущей папки: иначе бот, запущенный из другого места, создал бы
    новую пустую базу рядом с собой."""
    path = Path(value) if value else Path("bot_data.db")
    if not path.is_absolute():
        path = BASE_DIR / path
    return str(path)


DB_FILE = _resolve_db_file(os.getenv("DB_FILE"))

ROLE_WORKER = "worker"
ROLE_MANAGER = "manager"
ROLE_BRANCH_ADMIN = "branch_admin"
ROLE_SUPERADMIN = "superadmin"

MANAGEMENT_ROLES = (ROLE_MANAGER, ROLE_BRANCH_ADMIN, ROLE_SUPERADMIN)

# Значения schedule_requests.status
REQUEST_PENDING = "PENDING"
REQUEST_APPROVED = "APPROVED"
REQUEST_REJECTED = "REJECTED"
REQUEST_SUPERSEDED = "SUPERSEDED"  # менеджер сам назначил смену на эту дату

# Значения users.status
USER_PENDING = "pending"    # зарегистрировался, ждёт подтверждения Администратора
USER_ACTIVE = "active"      # работает
USER_INACTIVE = "inactive"  # уволен / отклонён: доступ закрыт, история остаётся

# Филиал первого Администратора: ему филиал не важен, он выбирает его кнопками
NO_BRANCH = "—"

SCHEMA_VERSION = 5

_UPSERT_SHIFT_SQL = (
    "INSERT INTO schedules (user_id, date_str, shift_time) VALUES (?, ?, ?) "
    "ON CONFLICT(user_id, date_str) DO UPDATE SET shift_time = excluded.shift_time"
)


def _connect():
    return aiosqlite.connect(DB_FILE)


async def init_db(first_superadmin_id: int, today: date | None = None):
    """Создание таблиц базы данных и регистрация первого суперадмина.

    today — день миграции (по умолчанию сегодня); параметр нужен тестам.
    """
    today = today or shifts._today()
    await _backup_before_migration(today)
    async with _connect() as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                telegram_id INTEGER PRIMARY KEY,
                full_name TEXT NOT NULL,
                branch TEXT NOT NULL,
                position TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'worker',
                status TEXT NOT NULL DEFAULT 'active'
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS schedules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                date_str TEXT NOT NULL,
                shift_time TEXT NOT NULL,
                FOREIGN KEY(user_id) REFERENCES users(telegram_id)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS schedule_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                date_str TEXT NOT NULL,
                desired_time TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'PENDING',
                FOREIGN KEY(user_id) REFERENCES users(telegram_id)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS system_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)
        await db.execute(
            "INSERT OR IGNORE INTO system_settings (key, value) VALUES ('is_paused', '0')"
        )
        await _migrate(db, today)

        if first_superadmin_id:
            async with db.execute("SELECT role FROM users WHERE telegram_id = ?", (first_superadmin_id,)) as cursor:
                user = await cursor.fetchone()
            if user:
                await db.execute(
                    "UPDATE users SET role = ?, status = ? WHERE telegram_id = ?",
                    (ROLE_SUPERADMIN, USER_ACTIVE, first_superadmin_id)
                )
            else:
                await db.execute(
                    "INSERT INTO users (telegram_id, full_name, branch, position, role, status) VALUES (?, ?, ?, ?, ?, ?)",
                    (first_superadmin_id, "Главный Администратор", NO_BRANCH, "Суперадмин", ROLE_SUPERADMIN, USER_ACTIVE)
                )
        await db.commit()


def _backup_path(today: date) -> Path:
    """bot_data.db.bak-ГГГГММДД рядом с базой; существующую копию не перезаписываем."""
    base = f"{DB_FILE}.bak-{today:%Y%m%d}"
    path, n = Path(base), 0
    while path.exists():
        n += 1
        path = Path(f"{base}-{n}")
    return path


def _sqlite_backup(src: str, dst: str):
    """Копия базы средствами SQLite (корректна и при открытой базе). Вызывать в потоке."""
    source = sqlite3.connect(src)
    try:
        target = sqlite3.connect(dst)
        try:
            source.backup(target)
        finally:
            target.close()
    finally:
        source.close()


async def _backup_before_migration(today: date) -> Path | None:
    """Если база старая (user_version < SCHEMA_VERSION и в ней есть таблицы) — копия до миграции."""
    if not Path(DB_FILE).exists():
        return None
    async with _connect() as db:
        async with db.execute("PRAGMA user_version") as cursor:
            version = (await cursor.fetchone())[0]
        async with db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' LIMIT 1") as cursor:
            has_tables = await cursor.fetchone() is not None
    if version >= SCHEMA_VERSION or not has_tables:
        return None
    target = _backup_path(today)
    await asyncio.to_thread(_sqlite_backup, DB_FILE, str(target))
    logger.info("Перед обновлением базы сделана копия: %s", target)
    return target


async def _migrate(db, today: date):
    """Обновление схемы старой базы. Версия хранится в PRAGMA user_version."""
    async with db.execute("PRAGMA user_version") as cursor:
        version = (await cursor.fetchone())[0]

    if version < 1:
        # 1. Даты «ДД.ММ» → «ГГГГ-ММ-ДД», год — ближайший ко дню миграции.
        #    Нераспознанные значения не трогаем.
        for select_sql, update_sql in (
            ("SELECT id, date_str FROM schedules", "UPDATE schedules SET date_str = ? WHERE id = ?"),
            ("SELECT id, date_str FROM schedule_requests", "UPDATE schedule_requests SET date_str = ? WHERE id = ?"),
        ):
            async with db.execute(select_sql) as cursor:
                rows = await cursor.fetchall()
            for row_id, date_str in rows:
                iso = parse_date_nearest(date_str, today)
                if iso and iso != date_str:
                    await db.execute(update_sql, (iso, row_id))
        # 2. Одна смена на сотрудника в день: оставляем последнюю запись
        await db.execute("""
            DELETE FROM schedules WHERE id NOT IN (
                SELECT MAX(id) FROM schedules GROUP BY user_id, date_str
            )
        """)
        await db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_schedules_user_date ON schedules(user_id, date_str)"
        )
        await db.execute("PRAGMA user_version = 1")

    if version < 2:
        # Статус пользователя. Все, кто уже есть в базе, — работают (active).
        async with db.execute("PRAGMA table_info(users)") as cursor:
            columns = {row[1] for row in await cursor.fetchall()}
        if "status" not in columns:
            await db.execute("ALTER TABLE users ADD COLUMN status TEXT NOT NULL DEFAULT 'active'")
        await db.execute("UPDATE users SET status = ?", (USER_ACTIVE,))
        await db.execute("CREATE INDEX IF NOT EXISTS idx_users_branch_status ON users(branch, status)")
        await db.execute("PRAGMA user_version = 2")

    if version < 3:
        # Отметки прихода по QR: ts — unix-время сообщения Telegram, date_str — местная дата ГГГГ-ММ-ДД
        await db.execute("""
            CREATE TABLE IF NOT EXISTS attendance (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                branch TEXT NOT NULL,
                ts INTEGER NOT NULL,
                date_str TEXT NOT NULL,
                note TEXT NOT NULL DEFAULT '',
                FOREIGN KEY(user_id) REFERENCES users(telegram_id)
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_attendance_user_date ON attendance(user_id, date_str)")
        await db.execute("PRAGMA user_version = 3")

    if version < 4:
        # Проверка места при отметке. Храним только расстояние до точки и погрешность (метры),
        # координаты сотрудника — нигде. Координаты точки филиала — не персональные данные.
        async with db.execute("PRAGMA table_info(attendance)") as cursor:
            columns = {row[1] for row in await cursor.fetchall()}
        if "geo_m" not in columns:
            await db.execute("ALTER TABLE attendance ADD COLUMN geo_m INTEGER")
        if "geo_acc" not in columns:
            await db.execute("ALTER TABLE attendance ADD COLUMN geo_acc INTEGER")
        if "geo_note" not in columns:
            await db.execute("ALTER TABLE attendance ADD COLUMN geo_note TEXT NOT NULL DEFAULT ''")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS branch_points (
                branch TEXT PRIMARY KEY,
                lat REAL NOT NULL,
                lon REAL NOT NULL,
                updated_at INTEGER NOT NULL
            )
        """)
        await db.execute("PRAGMA user_version = 4")

    if version < 5:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS user_devices (
                user_id INTEGER PRIMARY KEY,
                dev_hash TEXT NOT NULL,
                bound_at INTEGER NOT NULL
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS consents (
                user_id INTEGER NOT NULL,
                version TEXT NOT NULL,
                agreed_at INTEGER NOT NULL,
                PRIMARY KEY(user_id, version)
            )
        """)
        await db.execute("PRAGMA user_version = 5")


# ---------------------------------------------------------------------
# Пользователи
# ---------------------------------------------------------------------
async def get_user(telegram_id: int):
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM users WHERE telegram_id = ?", (telegram_id,)) as cursor:
            return await cursor.fetchone()


async def add_user(telegram_id: int, full_name: str, branch: str, position: str,
                   role: str = ROLE_WORKER, status: str = USER_ACTIVE):
    async with _connect() as db:
        await db.execute(
            "INSERT OR REPLACE INTO users (telegram_id, full_name, branch, position, role, status) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (telegram_id, full_name, branch, position, role, status)
        )
        await db.commit()


async def decide_registration(telegram_id: int, approve: bool):
    """Подтвердить (active) или отклонить (inactive) заявку на доступ.

    Условный UPDATE ... AND status = 'pending': из двух одновременных нажатий
    срабатывает одно. Возвращает пользователя (Row) или None, если заявка
    уже обработана или такого пользователя нет."""
    new_status = USER_ACTIVE if approve else USER_INACTIVE
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "UPDATE users SET status = ? WHERE telegram_id = ? AND status = ?",
            (new_status, telegram_id, USER_PENDING)
        )
        await db.commit()
        if cursor.rowcount != 1:
            return None
        async with db.execute("SELECT * FROM users WHERE telegram_id = ?", (telegram_id,)) as cursor:
            return await cursor.fetchone()


async def deactivate_user(telegram_id: int) -> int | None:
    """Сделать сотрудника неактивным и закрыть (REJECTED) его ожидающие заявки.
    Смены и история остаются.

    Последнего активного Администратора деактивировать нельзя — проверка в том же
    условном UPDATE, поэтому два Администратора не выключат друг друга одновременно.
    Возвращает число закрытых заявок или None, если статус не изменён
    (уже неактивен, ждёт подтверждения, последний Администратор, нет такого)."""
    async with _connect() as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            cursor = await db.execute(
                "UPDATE users SET status = ? WHERE telegram_id = ? AND status = ? "
                "AND (role != ? OR (SELECT COUNT(*) FROM users WHERE role = ? AND status = ?) > 1)",
                (USER_INACTIVE, telegram_id, USER_ACTIVE, ROLE_SUPERADMIN, ROLE_SUPERADMIN, USER_ACTIVE)
            )
            if cursor.rowcount != 1:
                await db.rollback()
                return None
            cursor = await db.execute(
                "UPDATE schedule_requests SET status = ? WHERE user_id = ? AND status = ?",
                (REQUEST_REJECTED, telegram_id, REQUEST_PENDING)
            )
            closed = cursor.rowcount
            await db.commit()
        except BaseException:
            await db.rollback()
            raise
        return closed


async def activate_user(telegram_id: int) -> bool:
    """Вернуть неактивного сотрудника в работу. False — он не был неактивным."""
    async with _connect() as db:
        cursor = await db.execute(
            "UPDATE users SET status = ? WHERE telegram_id = ? AND status = ?",
            (USER_ACTIVE, telegram_id, USER_INACTIVE)
        )
        await db.commit()
        return cursor.rowcount == 1


async def set_user_branch(telegram_id: int, branch: str) -> bool:
    async with _connect() as db:
        cursor = await db.execute("UPDATE users SET branch = ? WHERE telegram_id = ?", (branch, telegram_id))
        await db.commit()
        return cursor.rowcount == 1


async def update_user_role(telegram_id: int, role: str):
    async with _connect() as db:
        await db.execute("UPDATE users SET role = ? WHERE telegram_id = ?", (role, telegram_id))
        await db.commit()


async def count_superadmins(active_only: bool = False) -> int:
    """Число Администраторов; active_only — только активных."""
    async with _connect() as db:
        async with db.execute(
            "SELECT COUNT(*) FROM users WHERE role = ? AND (? = 0 OR status = ?)",
            (ROLE_SUPERADMIN, int(active_only), USER_ACTIVE)
        ) as cursor:
            res = await cursor.fetchone()
            return res[0] if res else 0


async def get_all_users():
    """Все пользователи, с любым статусом."""
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM users") as cursor:
            return await cursor.fetchall()


async def get_active_users():
    """Активные пользователи — для рассылки и оповещения о паузе."""
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM users WHERE status = ?", (USER_ACTIVE,)) as cursor:
            return await cursor.fetchall()


async def get_branch_users(branch: str, status: str = USER_ACTIVE):
    """Сотрудники филиала с данным статусом (по умолчанию — активные), по ФИО."""
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM users WHERE branch = ? AND status = ? ORDER BY full_name",
            (branch, status)
        ) as cursor:
            return await cursor.fetchall()


async def get_managers_and_admins(branch: str):
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM users WHERE branch = ? AND role IN (?, ?) AND status = ?",
            (branch, ROLE_MANAGER, ROLE_BRANCH_ADMIN, USER_ACTIVE)
        ) as cursor:
            return await cursor.fetchall()


async def get_superadmins():
    """Активные Администраторы."""
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM users WHERE role = ? AND status = ?", (ROLE_SUPERADMIN, USER_ACTIVE)
        ) as cursor:
            return await cursor.fetchall()


async def get_request_recipients(branch: str, exclude_id: int | None = None):
    """Кому доставить заявку сотрудника: активные Менеджеры и Управляющие филиала,
    а если их в филиале нет — активные Администраторы (чтобы заявка не терялась).

    exclude_id — автор заявки: свою заявку руководитель не получает и решать не может.
    """
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM users WHERE branch = ? AND role IN (?, ?) AND status = ? "
            "AND (? IS NULL OR telegram_id != ?)",
            (branch, ROLE_MANAGER, ROLE_BRANCH_ADMIN, USER_ACTIVE, exclude_id, exclude_id)
        ) as cursor:
            rows = await cursor.fetchall()
        if rows:
            return rows
        async with db.execute(
            "SELECT * FROM users WHERE role = ? AND status = ? AND (? IS NULL OR telegram_id != ?)",
            (ROLE_SUPERADMIN, USER_ACTIVE, exclude_id, exclude_id)
        ) as cursor:
            return await cursor.fetchall()


# ---------------------------------------------------------------------
# Расписание
# ---------------------------------------------------------------------
async def get_user_schedule(user_id: int, date_from: str | None = None, date_to: str | None = None):
    """Смены сотрудника по дате. date_from/date_to — «ГГГГ-ММ-ДД» включительно, None — без границы."""
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT date_str, shift_time FROM schedules WHERE user_id = ? "
            "AND (? IS NULL OR date_str >= ?) AND (? IS NULL OR date_str <= ?) "
            "ORDER BY date_str",
            (user_id, date_from, date_from, date_to, date_to)
        ) as cursor:
            return await cursor.fetchall()


async def get_branch_schedule(branch: str, date_from: str | None = None, date_to: str | None = None):
    """Сотрудники филиала и их смены одним запросом: [{full_name, position, shifts}].

    Фильтр по датам стоит в условии JOIN, поэтому сотрудник без смен
    в этом периоде всё равно попадает в список (с пустым shifts).
    """
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("""
            SELECT u.telegram_id, u.full_name, u.position, s.date_str, s.shift_time
            FROM users u
            LEFT JOIN schedules s ON s.user_id = u.telegram_id
                AND (? IS NULL OR s.date_str >= ?)
                AND (? IS NULL OR s.date_str <= ?)
            WHERE u.branch = ? AND u.status = ?
            ORDER BY u.telegram_id, s.date_str
        """, (date_from, date_from, date_to, date_to, branch, USER_ACTIVE)) as cursor:
            rows = await cursor.fetchall()

    employees = {}
    for r in rows:
        emp = employees.setdefault(r['telegram_id'], {"full_name": r['full_name'], "position": r['position'], "shifts": []})
        if r['date_str'] is not None:
            emp["shifts"].append((r['date_str'], r['shift_time']))
    return list(employees.values())


async def set_shift(user_id: int, date_str: str, shift_time: str) -> int:
    """Назначить смену. Ожидающие заявки сотрудника на эту дату закрываются
    (SUPERSEDED), чтобы их «Принять» не перетёрло смену от менеджера.
    Возвращает число закрытых заявок."""
    async with _connect() as db:
        await db.execute(_UPSERT_SHIFT_SQL, (user_id, date_str, shift_time))
        cursor = await db.execute(
            "UPDATE schedule_requests SET status = ? WHERE user_id = ? AND date_str = ? AND status = ?",
            (REQUEST_SUPERSEDED, user_id, date_str, REQUEST_PENDING)
        )
        await db.commit()
        return cursor.rowcount


# ---------------------------------------------------------------------
# Заявки на изменение расписания
# ---------------------------------------------------------------------
async def create_request(user_id: int, date_str: str, desired_time: str) -> int:
    async with _connect() as db:
        cursor = await db.execute(
            "INSERT INTO schedule_requests (user_id, date_str, desired_time, status) VALUES (?, ?, ?, 'PENDING')",
            (user_id, date_str, desired_time)
        )
        await db.commit()
        return cursor.lastrowid


async def get_pending_requests(branch: str):
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("""
            SELECT sr.id, sr.user_id, sr.date_str, sr.desired_time, u.full_name, u.position
            FROM schedule_requests sr
            JOIN users u ON sr.user_id = u.telegram_id
            WHERE u.branch = ? AND sr.status = ? AND u.status = ?
        """, (branch, REQUEST_PENDING, USER_ACTIVE)) as cursor:
            return await cursor.fetchall()


async def get_request_branch(req_id: int):
    """Филиал сотрудника, подавшего заявку (None, если заявки нет)."""
    async with _connect() as db:
        async with db.execute("""
            SELECT u.branch FROM schedule_requests sr
            JOIN users u ON sr.user_id = u.telegram_id
            WHERE sr.id = ?
        """, (req_id,)) as cursor:
            row = await cursor.fetchone()
            return row[0] if row else None


async def get_request_info(req_id: int):
    """Автор заявки и его филиал: Row(user_id, branch) или None, если заявки нет."""
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("""
            SELECT sr.user_id, u.branch FROM schedule_requests sr
            JOIN users u ON sr.user_id = u.telegram_id
            WHERE sr.id = ?
        """, (req_id,)) as cursor:
            return await cursor.fetchone()


async def decide_request(req_id: int, approve: bool):
    """Принять/отклонить заявку. Возвращает заявку (Row) или None, если её нет
    или она уже обработана.

    Два менеджера могут нажать кнопки одновременно: статус меняется условным
    UPDATE ... AND status = 'PENDING' внутри BEGIN IMMEDIATE, и смену пишет
    только тот, чей UPDATE изменил строку.
    """
    new_status = REQUEST_APPROVED if approve else REQUEST_REJECTED
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        try:
            cursor = await db.execute(
                "UPDATE schedule_requests SET status = ? WHERE id = ? AND status = ?",
                (new_status, req_id, REQUEST_PENDING)
            )
            if cursor.rowcount != 1:
                await db.rollback()
                return None
            async with db.execute("SELECT * FROM schedule_requests WHERE id = ?", (req_id,)) as cursor:
                req = await cursor.fetchone()
            if approve:
                await db.execute(_UPSERT_SHIFT_SQL, (req['user_id'], req['date_str'], req['desired_time']))
            await db.commit()
        except BaseException:
            await db.rollback()
            raise
        return req


# ---------------------------------------------------------------------
# Отметки прихода (QR)
# ---------------------------------------------------------------------
async def add_attendance(user_id: int, branch: str, ts: int, date_str: str, note: str) -> int | None:
    """Отметить приход: одна отметка на сотрудника в день.

    Проверка и запись — в одной транзакции BEGIN IMMEDIATE, поэтому два
    одновременных скана не дадут двух отметок. Возвращает None, если отметка
    записана, или ts уже существующей отметки за этот день."""
    async with _connect() as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            async with db.execute(
                "SELECT ts FROM attendance WHERE user_id = ? AND date_str = ? ORDER BY ts LIMIT 1",
                (user_id, date_str)
            ) as cursor:
                row = await cursor.fetchone()
            if row:
                await db.rollback()
                return row[0]
            await db.execute(
                "INSERT INTO attendance (user_id, branch, ts, date_str, note) VALUES (?, ?, ?, ?, ?)",
                (user_id, branch, ts, date_str, note)
            )
            await db.commit()
        except BaseException:
            await db.rollback()
            raise
        return None


async def get_attendance(user_id: int, date_str: str):
    """Отметки сотрудника за день (по времени)."""
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM attendance WHERE user_id = ? AND date_str = ? ORDER BY ts",
            (user_id, date_str)
        ) as cursor:
            return await cursor.fetchall()


async def set_attendance_geo(attendance_id: int, geo_m: int | None, geo_acc: int | None, geo_note: str) -> bool:
    """Записать к отметке результат проверки места (geo.assess): только расстояние и погрешность
    в метрах и пометку — координат сотрудника здесь нет и быть не должно.
    Засчитывается первая проверка: geo_m IS NULL и пустая geo_note. False — уже записано или нет такой отметки."""
    async with _connect() as db:
        cursor = await db.execute(
            "UPDATE attendance SET geo_m = ?, geo_acc = ?, geo_note = ? WHERE id = ? AND geo_m IS NULL AND geo_note = ''",
            (geo_m, geo_acc, geo_note, attendance_id)
        )
        await db.commit()
        return cursor.rowcount == 1


# ---------------------------------------------------------------------
# Точки филиалов (координаты места работы, не сотрудников)
# ---------------------------------------------------------------------
async def set_branch_point(branch: str, lat: float, lon: float, updated_at: int):
    async with _connect() as db:
        await db.execute(
            "INSERT INTO branch_points (branch, lat, lon, updated_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(branch) DO UPDATE SET lat = excluded.lat, lon = excluded.lon, "
            "updated_at = excluded.updated_at",
            (branch, lat, lon, updated_at)
        )
        await db.commit()


async def get_branch_point(branch: str):
    """Row(lat, lon, updated_at) или None, если точка филиала не задана."""
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT lat, lon, updated_at FROM branch_points WHERE branch = ?", (branch,)
        ) as cursor:
            return await cursor.fetchone()


# ---------------------------------------------------------------------
# Пауза бота
# ---------------------------------------------------------------------
async def is_bot_paused() -> bool:
    async with _connect() as db:
        async with db.execute("SELECT value FROM system_settings WHERE key = 'is_paused'") as cursor:
            res = await cursor.fetchone()
            return res[0] == '1' if res else False


async def set_bot_paused(paused: bool):
    val = '1' if paused else '0'
    async with _connect() as db:
        await db.execute("UPDATE system_settings SET value = ? WHERE key = 'is_paused'", (val,))
        await db.commit()


# ---------------------------------------------------------------------
# Системные настройки (system_settings)
# ---------------------------------------------------------------------
async def get_setting(key: str) -> str | None:
    async with _connect() as db:
        async with db.execute("SELECT value FROM system_settings WHERE key = ?", (key,)) as cursor:
            row = await cursor.fetchone()
            return row[0] if row else None


async def set_setting(key: str, value: str):
    async with _connect() as db:
        await db.execute(
            "INSERT INTO system_settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        await db.commit()


async def swap_setting(key: str, value: str) -> str | None:
    """Атомарно записать value по key и вернуть прежнее значение (или None)."""
    async with _connect() as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            async with db.execute("SELECT value FROM system_settings WHERE key = ?", (key,)) as cursor:
                row = await cursor.fetchone()
            await db.execute(
                "INSERT INTO system_settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
            await db.commit()
            return row[0] if row else None
        except BaseException:
            await db.rollback()
            raise


async def delete_setting(key: str) -> bool:
    async with _connect() as db:
        cursor = await db.execute("DELETE FROM system_settings WHERE key = ?", (key,))
        await db.commit()
        return cursor.rowcount == 1


async def pop_setting(key: str) -> str | None:
    """Атомарно прочитать и удалить настройку (для одноразовых токенов и отвязки)."""
    async with _connect() as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            async with db.execute("SELECT value FROM system_settings WHERE key = ?", (key,)) as cursor:
                row = await cursor.fetchone()
            if not row:
                await db.rollback()
                return None
            await db.execute("DELETE FROM system_settings WHERE key = ?", (key,))
            await db.commit()
            return row[0]
        except BaseException:
            await db.rollback()
            raise


async def get_settings_by_prefix(prefix: str) -> list[tuple[str, str]]:
    """Все пары (key, value), у которых ключ начинается с prefix."""
    async with _connect() as db:
        async with db.execute(
            "SELECT key, value FROM system_settings WHERE substr(key, 1, ?) = ?",
            (len(prefix), prefix),
        ) as cursor:
            return [(r[0], r[1]) for r in await cursor.fetchall()]


# ---------------------------------------------------------------------
# Согласие и телефон для отметок (только HMAC, исходную метку не принимаем)
# ---------------------------------------------------------------------
async def has_consent(user_id: int, version: str) -> bool:
    async with _connect() as db:
        async with db.execute(
            "SELECT 1 FROM consents WHERE user_id = ? AND version = ?", (user_id, version)
        ) as cursor:
            return await cursor.fetchone() is not None


async def agree_consent(user_id: int, version: str, agreed_at: int):
    """Повторное согласие не меняет время первого принятия версии."""
    async with _connect() as db:
        await db.execute(
            "INSERT OR IGNORE INTO consents (user_id, version, agreed_at) VALUES (?, ?, ?)",
            (user_id, version, agreed_at)
        )
        await db.commit()


async def get_device(user_id: int):
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM user_devices WHERE user_id = ?", (user_id,)) as cursor:
            return await cursor.fetchone()


async def bind_device(user_id: int, dev_hash: str, bound_at: int) -> bool:
    """Атомарно привязать первый телефон либо проверить прежний.

    Пустой хэш означает сброс Управляющим. Две конкурентные первые отметки
    не могут привязать разные телефоны: проверка и запись в одной транзакции.
    """
    if not dev_hash:
        return False
    async with _connect() as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            await db.execute(
                "INSERT OR IGNORE INTO user_devices (user_id, dev_hash, bound_at) VALUES (?, ?, ?)",
                (user_id, dev_hash, bound_at)
            )
            await db.execute(
                "UPDATE user_devices SET dev_hash = ?, bound_at = ? WHERE user_id = ? AND dev_hash = ''",
                (dev_hash, bound_at, user_id)
            )
            async with db.execute(
                "SELECT dev_hash FROM user_devices WHERE user_id = ?", (user_id,)
            ) as cursor:
                row = await cursor.fetchone()
            accepted = row[0] == dev_hash
            await db.commit()
        except BaseException:
            await db.rollback()
            raise
        return accepted


async def unbind_device(user_id: int):
    """Сбросить привязку без удаления записи."""
    async with _connect() as db:
        await db.execute(
            "UPDATE user_devices SET dev_hash = '', bound_at = 0 WHERE user_id = ?", (user_id,)
        )
        await db.commit()


async def get_branch_attendance_report_data(branch: str, date_from: str, date_to: str):
    """Три SELECT на филиал: активные сотрудники, график и отметки периода.

    Состав филиала определяется текущими users.branch и users.status.
    """
    async with _connect() as connection:
        connection.row_factory = aiosqlite.Row
        async with connection.execute(
            "SELECT telegram_id, full_name FROM users WHERE branch = ? AND status = ? ORDER BY full_name, telegram_id",
            (branch, USER_ACTIVE),
        ) as cursor:
            employees = await cursor.fetchall()
        async with connection.execute(
            "SELECT s.user_id, s.date_str, s.shift_time FROM schedules s "
            "JOIN users u ON u.telegram_id = s.user_id "
            "WHERE u.branch = ? AND u.status = ? AND s.date_str >= ? AND s.date_str <= ?",
            (branch, USER_ACTIVE, date_from, date_to),
        ) as cursor:
            schedules = await cursor.fetchall()
        async with connection.execute(
            "SELECT a.user_id, a.date_str, a.note, a.geo_note FROM attendance a "
            "JOIN users u ON u.telegram_id = a.user_id "
            "WHERE u.branch = ? AND u.status = ? AND a.date_str >= ? AND a.date_str <= ?",
            (branch, USER_ACTIVE, date_from, date_to),
        ) as cursor:
            attendance = await cursor.fetchall()
    return employees, schedules, attendance
