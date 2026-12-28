"""Работа с базой данных SQLite (aiosqlite). Весь SQL бота и API живёт здесь."""
import asyncio
from contextlib import asynccontextmanager
import hashlib
import logging
import os
import re
import secrets
import sqlite3
import time
from datetime import date, datetime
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
ROLE_HR = "hr"
ROLE_OPS_DIRECTOR = "ops_director"
ROLE_OWNER = "owner"
ROLE_SUPERADMIN = "superadmin"

ALL_ROLES = (
    ROLE_WORKER,
    ROLE_MANAGER,
    ROLE_BRANCH_ADMIN,
    ROLE_HR,
    ROLE_OPS_DIRECTOR,
    ROLE_OWNER,
    ROLE_SUPERADMIN,
)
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
NO_BRANCH_CODE = "000000"

SCHEMA_VERSION = 7

BRANCH_CODE_RE = re.compile(r"^[A-Z0-9]{6}$")
_CODE_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"

_DEFAULT_BRANCH_SLUGS = {
    "Гагарина": "gagarina",
    "Абая": "abaya",
}

_CYR_TO_LAT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
    "ә": "a", "ғ": "g", "қ": "q", "ң": "n", "ө": "o", "ұ": "u", "ү": "u",
    "һ": "h", "і": "i",
}

# Однобуквенное приведение русских и казахских букв к ближайшей по звучанию латинской букве
_CHAR_TO_SINGLE_LAT = {
    "а": "A", "б": "B", "в": "V", "г": "G", "д": "D", "е": "E", "ё": "E",
    "ж": "Z", "з": "Z", "и": "I", "й": "Y", "к": "K", "л": "L", "м": "M",
    "н": "N", "о": "O", "п": "P", "р": "R", "с": "S", "т": "T", "у": "U",
    "ф": "F", "х": "H", "ц": "C", "ч": "C", "ш": "S", "щ": "S",
    "ы": "Y", "э": "E", "ю": "U", "я": "Y",
    "ә": "A", "ғ": "G", "қ": "K", "ң": "N", "ө": "O", "ұ": "U", "ү": "U",
    "һ": "H", "і": "I",
}


def _char_to_latin(ch: str) -> str:
    if ch.isascii() and ch.isalpha():
        return ch.upper()
    return _CHAR_TO_SINGLE_LAT.get(ch.lower(), "")


def to_single_latin_letter(text: str) -> str:
    """Первая буква текста в виде одной заглавной латинской буквы (A-Z)."""
    for ch in (text or ""):
        lat = _char_to_latin(ch)
        if lat:
            return lat
    return "X"


def extract_initials(full_name: str) -> str:
    """Инициалы ФИО в латинице (по 1 букве на слово, без пробелов и дефисов)."""
    parts = re.findall(r"[^\s\-_.,/]+", full_name or "")
    letters = []
    for part in parts:
        for ch in part:
            lat = _char_to_latin(ch)
            if lat:
                letters.append(lat)
                break
    return "".join(letters) or "X"


def normalize_branch_code(branch_code: str) -> str:
    """Проверить и привести 6-символьный код филиала к формату [A-Z0-9]{6}."""
    clean = (branch_code or "").strip().upper()
    if not BRANCH_CODE_RE.fullmatch(clean):
        raise ValueError("Код филиала должен состоять ровно из 6 латинских букв или цифр.")
    return clean


def generate_branch_code(name: str, existing_codes: set[str] | None = None) -> str:
    """Сгенерировать уникальный 6-символьный код филиала [A-Z0-9]{6} без пробелов и дефисов."""
    chars = []
    for ch in (name or ""):
        if ch.isascii() and ch.isdigit():
            chars.append(ch)
        else:
            lat = _char_to_latin(ch)
            if lat:
                chars.append(lat)
    base = "".join(chars) or "BR"
    existing = existing_codes or set()
    cand = base[:6].ljust(6, "0")
    if cand not in existing:
        return cand
    for n in range(1, 100):
        suffix = str(n)
        head_len = 6 - len(suffix)
        cand = base[:head_len].ljust(head_len, "0") + suffix
        if cand not in existing:
            return cand
    while True:
        tail = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(3))
        cand = base[:3].ljust(3, "0") + tail
        if cand not in existing:
            return cand


def generate_employee_code(
    created_at: int,
    full_name: str,
    branch_code: str | None,
    position: str,
    existing_codes: set[str] | None = None,
    fallback_date: date | None = None,
) -> str:
    """Персональный код сотрудника (латиница/цифры, без пробелов и дефисов):
    ГГГГММДД + инициалы ФИО + 6-символьный код филиала + 1-я буква должности + 3 случайных символа.
    """
    if created_at and int(created_at) > 0:
        reg_date = datetime.fromtimestamp(int(created_at)).strftime("%Y%m%d")
    else:
        reg_date = (fallback_date or shifts._today()).strftime("%Y%m%d")
    initials = extract_initials(full_name)
    bcode = normalize_branch_code(branch_code) if branch_code else NO_BRANCH_CODE
    pos_letter = to_single_latin_letter(position)
    prefix = f"{reg_date}{initials}{bcode}{pos_letter}"
    existing = existing_codes or set()
    for _ in range(100):
        rand3 = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(3))
        code = f"{prefix}{rand3}"
        if code not in existing:
            return code
    raise RuntimeError("Не удалось сгенерировать уникальный код сотрудника.")

_UPSERT_SHIFT_SQL = (
    "INSERT INTO schedules (user_id, date_str, shift_time) VALUES (?, ?, ?) "
    "ON CONFLICT(user_id, date_str) DO UPDATE SET shift_time = excluded.shift_time"
)


def _slugify_branch(name: str, existing_codes: set[str] | None = None) -> str:
    """Преобразует название филиала в уникальный код [a-z0-9]{1,20} для QR и URL."""
    if name in _DEFAULT_BRANCH_SLUGS and (existing_codes is None or _DEFAULT_BRANCH_SLUGS[name] not in existing_codes):
        return _DEFAULT_BRANCH_SLUGS[name]
    raw = "".join(_CYR_TO_LAT.get(ch, ch) for ch in name.lower())
    base = re.sub(r"[^a-z0-9]", "", raw)[:16]
    if not base:
        base = "b" + hashlib.sha256(name.encode("utf-8")).hexdigest()[:8]
    code = base
    n = 1
    existing = existing_codes or set()
    while code in existing:
        suffix = str(n)
        code = base[: max(1, 20 - len(suffix))] + suffix
        n += 1
    return code


def _connect():
    return aiosqlite.connect(DB_FILE)


@asynccontextmanager
async def open_db(foreign_keys: bool = True, row_factory=aiosqlite.Row):
    """Открыть соединение SQLite с оптимальными PRAGMA для конкурентной работы."""
    async with _connect() as conn:
        await conn.execute("PRAGMA busy_timeout = 5000")
        await conn.execute("PRAGMA synchronous = NORMAL")
        await conn.execute(f"PRAGMA foreign_keys = {'ON' if foreign_keys else 'OFF'}")
        if row_factory is not None:
            conn.row_factory = row_factory
        yield conn


async def init_db(first_superadmin_id: int, today: date | None = None):
    """Создание таблиц базы данных и регистрация первого суперадмина.

    today — день миграции (по умолчанию сегодня); параметр нужен тестам.
    """
    today = today or shifts._today()
    await _backup_before_migration(today)
    async with _connect() as db:
        await db.execute("PRAGMA busy_timeout = 5000")
        await db.execute("PRAGMA journal_mode = WAL")
        await db.execute("PRAGMA synchronous = NORMAL")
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
            async with db.execute(
                "SELECT role, full_name, position, created_at, employee_code FROM users WHERE telegram_id = ?",
                (first_superadmin_id,),
            ) as cursor:
                user = await cursor.fetchone()
            if user:
                emp_code = user[4] or ""
                if not emp_code:
                    async with db.execute("SELECT employee_code FROM users WHERE employee_code != ''") as c_emp:
                        existing_emp = {r[0] for r in await c_emp.fetchall()}
                    emp_code = generate_employee_code(
                        user[3] or 0, user[1], NO_BRANCH_CODE, user[2], existing_emp, fallback_date=today
                    )
                await db.execute(
                    "UPDATE users SET role = ?, status = ?, employee_code = ? WHERE telegram_id = ?",
                    (ROLE_SUPERADMIN, USER_ACTIVE, emp_code, first_superadmin_id),
                )
            else:
                async with db.execute("SELECT employee_code FROM users WHERE employee_code != ''") as c_emp:
                    existing_emp = {r[0] for r in await c_emp.fetchall()}
                reg_ts = (
                    int(time.time())
                    if today == shifts._today()
                    else int(datetime(today.year, today.month, today.day, 12, 0).timestamp())
                )
                emp_code = generate_employee_code(
                    reg_ts, "Главный Администратор", NO_BRANCH_CODE, "Суперадмин", existing_emp, fallback_date=today
                )
                await db.execute(
                    "INSERT INTO users "
                    "(telegram_id, full_name, branch, position, role, status, created_at, employee_code) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        first_superadmin_id,
                        "Главный Администратор",
                        NO_BRANCH,
                        "Суперадмин",
                        ROLE_SUPERADMIN,
                        USER_ACTIVE,
                        reg_ts,
                        emp_code,
                    ),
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

    if version < 6:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS branches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code TEXT NOT NULL UNIQUE,
                name TEXT NOT NULL UNIQUE,
                address TEXT NOT NULL DEFAULT '',
                info_json TEXT NOT NULL DEFAULT '{}',
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at INTEGER NOT NULL DEFAULT 0
            )
        """)
        for b_name, b_code in _DEFAULT_BRANCH_SLUGS.items():
            await db.execute(
                "INSERT OR IGNORE INTO branches (code, name, is_active, created_at) VALUES (?, ?, 1, 0)",
                (b_code, b_name),
            )
        async with db.execute("SELECT code FROM branches") as cursor:
            existing_codes = {r[0] for r in await cursor.fetchall()}
        async with db.execute(
            "SELECT DISTINCT branch FROM users WHERE branch != '' AND branch != ?",
            (NO_BRANCH,),
        ) as cursor:
            user_branches = [r[0] for r in await cursor.fetchall()]
        for b_name in user_branches:
            async with db.execute("SELECT 1 FROM branches WHERE name = ?", (b_name,)) as c2:
                if await c2.fetchone() is None:
                    code = _slugify_branch(b_name, existing_codes)
                    existing_codes.add(code)
                    await db.execute(
                        "INSERT OR IGNORE INTO branches (code, name, is_active, created_at) VALUES (?, ?, 1, 0)",
                        (code, b_name),
                    )

        async with db.execute("PRAGMA table_info(users)") as cursor:
            user_cols = {row[1] for row in await cursor.fetchall()}
        if "branch_id" not in user_cols:
            await db.execute("ALTER TABLE users ADD COLUMN branch_id INTEGER")
        if "created_at" not in user_cols:
            await db.execute("ALTER TABLE users ADD COLUMN created_at INTEGER NOT NULL DEFAULT 0")
        await db.execute(
            "UPDATE users SET branch_id = (SELECT id FROM branches WHERE branches.name = users.branch) "
            "WHERE branch_id IS NULL AND branch != '' AND branch != ?",
            (NO_BRANCH,),
        )

        await db.execute("""
            CREATE TABLE IF NOT EXISTS invite_links (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                token_hash TEXT NOT NULL UNIQUE,
                target_role TEXT NOT NULL,
                branch_id INTEGER,
                created_by INTEGER NOT NULL,
                created_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                max_uses INTEGER,
                uses_count INTEGER NOT NULL DEFAULT 0,
                revoked INTEGER NOT NULL DEFAULT 0,
                note TEXT NOT NULL DEFAULT '',
                FOREIGN KEY(branch_id) REFERENCES branches(id),
                FOREIGN KEY(created_by) REFERENCES users(telegram_id)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS comments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                branch_id INTEGER NOT NULL,
                author_id INTEGER NOT NULL,
                target_date TEXT NOT NULL,
                shift_id INTEGER,
                body TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                FOREIGN KEY(branch_id) REFERENCES branches(id),
                FOREIGN KEY(author_id) REFERENCES users(telegram_id),
                FOREIGN KEY(shift_id) REFERENCES schedules(id)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS comment_mentions (
                comment_id INTEGER NOT NULL,
                mentioned_user_id INTEGER NOT NULL,
                PRIMARY KEY(comment_id, mentioned_user_id),
                FOREIGN KEY(comment_id) REFERENCES comments(id) ON DELETE CASCADE,
                FOREIGN KEY(mentioned_user_id) REFERENCES users(telegram_id)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS colleague_links (
                user_id INTEGER NOT NULL,
                colleague_id INTEGER NOT NULL,
                branch_id INTEGER NOT NULL,
                created_at INTEGER NOT NULL,
                PRIMARY KEY(user_id, colleague_id),
                FOREIGN KEY(user_id) REFERENCES users(telegram_id),
                FOREIGN KEY(colleague_id) REFERENCES users(telegram_id),
                FOREIGN KEY(branch_id) REFERENCES branches(id)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS manager_team_links (
                manager_id INTEGER NOT NULL,
                worker_id INTEGER NOT NULL,
                branch_id INTEGER NOT NULL,
                created_at INTEGER NOT NULL,
                PRIMARY KEY(manager_id, worker_id),
                FOREIGN KEY(manager_id) REFERENCES users(telegram_id),
                FOREIGN KEY(worker_id) REFERENCES users(telegram_id),
                FOREIGN KEY(branch_id) REFERENCES branches(id)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS staffing_rates (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                salary_type TEXT NOT NULL CHECK(salary_type IN ('hourly', 'per_shift', 'fixed_plus_bonus')),
                base_rate INTEGER NOT NULL CHECK(base_rate >= 0),
                bonus_percent_bp INTEGER NOT NULL DEFAULT 0 CHECK(bonus_percent_bp >= 0 AND bonus_percent_bp <= 10000),
                effective_from TEXT NOT NULL,
                updated_by INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                FOREIGN KEY(user_id) REFERENCES users(telegram_id),
                FOREIGN KEY(updated_by) REFERENCES users(telegram_id)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS sales_plans (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                branch_id INTEGER NOT NULL,
                period_month TEXT NOT NULL,
                target_amount INTEGER NOT NULL CHECK(target_amount >= 0),
                actual_amount INTEGER NOT NULL DEFAULT 0 CHECK(actual_amount >= 0),
                updated_at INTEGER NOT NULL,
                UNIQUE(user_id, period_month),
                FOREIGN KEY(user_id) REFERENCES users(telegram_id),
                FOREIGN KEY(branch_id) REFERENCES branches(id)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS branch_revenue_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                branch_id INTEGER NOT NULL,
                date_str TEXT NOT NULL,
                hour_slot INTEGER,
                revenue_amount INTEGER NOT NULL CHECK(revenue_amount >= 0),
                recorded_at INTEGER NOT NULL,
                FOREIGN KEY(branch_id) REFERENCES branches(id)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS timesheets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                branch_id INTEGER NOT NULL,
                date_str TEXT NOT NULL,
                planned_minutes INTEGER NOT NULL DEFAULT 0 CHECK(planned_minutes >= 0),
                actual_minutes INTEGER NOT NULL DEFAULT 0 CHECK(actual_minutes >= 0),
                late_minutes INTEGER NOT NULL DEFAULT 0 CHECK(late_minutes >= 0),
                status TEXT NOT NULL DEFAULT 'auto' CHECK(status IN ('auto', 'verified', 'adjusted')),
                verified_by INTEGER,
                accrued_pay INTEGER NOT NULL DEFAULT 0 CHECK(accrued_pay >= 0),
                updated_at INTEGER NOT NULL DEFAULT 0,
                UNIQUE(user_id, date_str),
                FOREIGN KEY(user_id) REFERENCES users(telegram_id),
                FOREIGN KEY(branch_id) REFERENCES branches(id),
                FOREIGN KEY(verified_by) REFERENCES users(telegram_id)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS weekly_efficiency (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                week_start TEXT NOT NULL,
                branch_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                score REAL NOT NULL DEFAULT 0,
                rank INTEGER NOT NULL DEFAULT 0,
                is_top1_bonus INTEGER NOT NULL DEFAULT 0,
                bonus_amount INTEGER NOT NULL DEFAULT 0,
                UNIQUE(week_start, branch_id, user_id),
                FOREIGN KEY(branch_id) REFERENCES branches(id),
                FOREIGN KEY(user_id) REFERENCES users(telegram_id)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS knowledge_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                category TEXT NOT NULL CHECK(category IN (
                    'about_app', 'branch_info', 'chain_history',
                    'menu', 'processes', 'vacancies', 'checklist'
                )),
                branch_id INTEGER,
                title TEXT NOT NULL,
                content TEXT NOT NULL,
                order_index INTEGER NOT NULL DEFAULT 0,
                is_active INTEGER NOT NULL DEFAULT 1,
                FOREIGN KEY(branch_id) REFERENCES branches(id)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS checklist_completions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                item_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                date_str TEXT NOT NULL,
                completed_at INTEGER NOT NULL,
                notes TEXT NOT NULL DEFAULT '',
                UNIQUE(item_id, user_id, date_str),
                FOREIGN KEY(item_id) REFERENCES knowledge_items(id),
                FOREIGN KEY(user_id) REFERENCES users(telegram_id)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS audit_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type TEXT NOT NULL,
                actor_id INTEGER,
                branch_id INTEGER,
                payload_json TEXT NOT NULL DEFAULT '{}',
                created_at INTEGER NOT NULL
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS refresh_tokens (
                jti TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                dev_hash TEXT NOT NULL,
                expires_at INTEGER NOT NULL,
                revoked INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL,
                FOREIGN KEY(user_id) REFERENCES users(telegram_id)
            )
        """)

        await db.execute("CREATE INDEX IF NOT EXISTS idx_users_branch_id ON users(branch_id, status)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_schedules_date_user ON schedules(date_str, user_id)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_attendance_date_branch ON attendance(date_str, branch)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_invite_links_branch ON invite_links(branch_id, revoked)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_comments_branch_date ON comments(branch_id, target_date, created_at)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_comment_mentions_user ON comment_mentions(mentioned_user_id)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_staffing_rates_user_eff ON staffing_rates(user_id, effective_from DESC, id DESC)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_sales_plans_branch_month ON sales_plans(branch_id, period_month)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_revenue_branch_date_hour ON branch_revenue_logs(branch_id, date_str, hour_slot)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_timesheets_branch_date ON timesheets(branch_id, date_str)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_weekly_eff_week_branch ON weekly_efficiency(week_start, branch_id, rank)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_knowledge_cat_branch ON knowledge_items(category, branch_id, is_active, order_index)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_audit_events_type_created ON audit_events(event_type, created_at)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_refresh_tokens_user ON refresh_tokens(user_id, revoked)")
        await db.execute("PRAGMA user_version = 6")

    if version < 7:
        async with db.execute("PRAGMA table_info(branches)") as cursor:
            branch_cols = {row[1] for row in await cursor.fetchall()}
        if "branch_code" not in branch_cols:
            await db.execute("ALTER TABLE branches ADD COLUMN branch_code TEXT NOT NULL DEFAULT ''")

        async with db.execute("SELECT id, name, branch_code FROM branches ORDER BY id") as cursor:
            b_rows = await cursor.fetchall()
        existing_bcodes = {r[2] for r in b_rows if r[2]}
        bcode_by_id: dict[int, str] = {}
        bcode_by_name: dict[str, str] = {}
        for bid, bname, bcode in b_rows:
            if not bcode:
                bcode = generate_branch_code(bname, existing_bcodes)
                existing_bcodes.add(bcode)
                await db.execute("UPDATE branches SET branch_code = ? WHERE id = ?", (bcode, bid))
            bcode_by_id[bid] = bcode
            bcode_by_name[bname] = bcode
        await db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_branches_branch_code ON branches(branch_code)")

        async with db.execute("PRAGMA table_info(users)") as cursor:
            user_cols = {row[1] for row in await cursor.fetchall()}
        if "employee_code" not in user_cols:
            await db.execute("ALTER TABLE users ADD COLUMN employee_code TEXT NOT NULL DEFAULT ''")

        async with db.execute(
            "SELECT telegram_id, full_name, branch, branch_id, position, created_at, employee_code "
            "FROM users ORDER BY telegram_id"
        ) as cursor:
            u_rows = await cursor.fetchall()
        existing_emp = {r[6] for r in u_rows if r[6]}
        for uid, uname, ubranch, ubid, upos, ucreated, ucode in u_rows:
            if not ucode:
                bcode = (
                    bcode_by_id.get(ubid)
                    or (bcode_by_name.get(ubranch) if ubranch and ubranch != NO_BRANCH else None)
                    or NO_BRANCH_CODE
                )
                ucode = generate_employee_code(ucreated or 0, uname, bcode, upos, existing_emp, fallback_date=today)
                existing_emp.add(ucode)
                await db.execute("UPDATE users SET employee_code = ? WHERE telegram_id = ?", (ucode, uid))
        await db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_employee_code ON users(employee_code)")
        await db.execute("PRAGMA user_version = 7")


# ---------------------------------------------------------------------
# Пользователи
# ---------------------------------------------------------------------
async def get_user(telegram_id: int):
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM users WHERE telegram_id = ?", (telegram_id,)) as cursor:
            return await cursor.fetchone()


async def get_user_by_employee_code(employee_code: str):
    clean = (employee_code or "").strip().upper()
    if not clean:
        return None
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM users WHERE employee_code = ?", (clean,)) as cursor:
            return await cursor.fetchone()


async def add_user(telegram_id: int, full_name: str, branch: str, position: str,
                   role: str = ROLE_WORKER, status: str = USER_ACTIVE,
                   branch_id: int | None = None, created_at: int = 0,
                   employee_code: str | None = None):
    async with _connect() as db:
        await db.execute("PRAGMA busy_timeout = 5000")
        await db.execute("BEGIN IMMEDIATE")
        try:
            branch_code = NO_BRANCH_CODE
            if branch_id is None and branch and branch != NO_BRANCH:
                async with db.execute("SELECT id, branch_code FROM branches WHERE name = ?", (branch,)) as cur:
                    row = await cur.fetchone()
                    if row:
                        branch_id, branch_code = row[0], row[1] or NO_BRANCH_CODE
            elif branch_id is not None:
                async with db.execute("SELECT branch_code FROM branches WHERE id = ?", (branch_id,)) as cur:
                    row = await cur.fetchone()
                    if row and row[0]:
                        branch_code = row[0]

            async with db.execute(
                "SELECT created_at, employee_code FROM users WHERE telegram_id = ?",
                (telegram_id,),
            ) as cur:
                existing = await cur.fetchone()

            if existing and existing[1] and employee_code is None:
                final_code = existing[1]
                final_created = created_at if created_at > 0 else (existing[0] or int(time.time()))
            else:
                final_created = created_at if created_at > 0 else int(time.time())
                if employee_code:
                    final_code = employee_code.strip().upper()
                else:
                    async with db.execute("SELECT employee_code FROM users WHERE employee_code != ''") as cur:
                        used_codes = {r[0] for r in await cur.fetchall()}
                    final_code = generate_employee_code(final_created, full_name, branch_code, position, used_codes)

            await db.execute(
                "INSERT INTO users "
                "(telegram_id, full_name, branch, position, role, status, branch_id, created_at, employee_code) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(telegram_id) DO UPDATE SET "
                "full_name = excluded.full_name, "
                "branch = excluded.branch, "
                "position = excluded.position, "
                "role = excluded.role, "
                "status = excluded.status, "
                "branch_id = excluded.branch_id, "
                "created_at = excluded.created_at, "
                "employee_code = excluded.employee_code",
                (telegram_id, full_name, branch, position, role, status, branch_id, final_created, final_code),
            )
            await db.commit()
            return final_code
        except BaseException:
            await db.rollback()
            raise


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
        await db.execute("PRAGMA busy_timeout = 5000")
        branch_id = None
        if branch and branch != NO_BRANCH:
            async with db.execute("SELECT id FROM branches WHERE name = ?", (branch,)) as cur:
                row = await cur.fetchone()
                if row:
                    branch_id = row[0]
        cursor = await db.execute(
            "UPDATE users SET branch = ?, branch_id = ? WHERE telegram_id = ?",
            (branch, branch_id, telegram_id),
        )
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


# ---------------------------------------------------------------------
# Филиалы и системные события (SCHEMA_VERSION >= 6)
# ---------------------------------------------------------------------
async def list_branches(active_only: bool = True):
    async with open_db() as db:
        sql = "SELECT * FROM branches"
        params = ()
        if active_only:
            sql += " WHERE is_active = 1"
        sql += " ORDER BY id"
        async with db.execute(sql, params) as cursor:
            return await cursor.fetchall()


async def get_branch(branch_id: int):
    async with open_db() as db:
        async with db.execute("SELECT * FROM branches WHERE id = ?", (branch_id,)) as cursor:
            return await cursor.fetchone()


async def get_branch_by_name(name: str):
    async with open_db() as db:
        async with db.execute("SELECT * FROM branches WHERE name = ?", (name,)) as cursor:
            return await cursor.fetchone()


async def get_branch_by_code(code: str):
    async with open_db() as db:
        async with db.execute("SELECT * FROM branches WHERE code = ?", (code,)) as cursor:
            return await cursor.fetchone()


async def get_branch_by_branch_code(branch_code: str):
    clean = (branch_code or "").strip().upper()
    if not clean:
        return None
    async with open_db() as db:
        async with db.execute("SELECT * FROM branches WHERE branch_code = ?", (clean,)) as cursor:
            return await cursor.fetchone()


async def create_branch(name: str, code: str | None = None, address: str = "",
                        info_json: str = "{}", created_at: int = 0,
                        branch_code: str | None = None) -> int:
    clean_name = name.strip()
    norm_bcode = normalize_branch_code(branch_code) if branch_code is not None else None
    async with open_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            async with db.execute("SELECT code, branch_code FROM branches") as cur:
                rows = await cur.fetchall()
            existing_codes = {r[0] for r in rows}
            existing_bcodes = {r[1] for r in rows if r[1]}
            if code is None:
                code = _slugify_branch(clean_name, existing_codes)
            if norm_bcode is None:
                norm_bcode = generate_branch_code(clean_name, existing_bcodes)
            cursor = await db.execute(
                "INSERT INTO branches (code, branch_code, name, address, info_json, is_active, created_at) "
                "VALUES (?, ?, ?, ?, ?, 1, ?)",
                (code, norm_bcode, clean_name, address.strip(), info_json, created_at),
            )
            branch_id = cursor.lastrowid
            await db.commit()
            return branch_id
        except BaseException:
            await db.rollback()
            raise


async def update_branch(branch_id: int, name: str | None = None, address: str | None = None,
                        info_json: str | None = None, is_active: int | None = None) -> bool:
    async with open_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            async with db.execute("SELECT * FROM branches WHERE id = ?", (branch_id,)) as cur:
                row = await cur.fetchone()
            if not row:
                await db.rollback()
                return False
            new_name = name.strip() if name is not None else row["name"]
            new_addr = address.strip() if address is not None else row["address"]
            new_info = info_json if info_json is not None else row["info_json"]
            new_active = is_active if is_active is not None else row["is_active"]
            await db.execute(
                "UPDATE branches SET name = ?, address = ?, info_json = ?, is_active = ? WHERE id = ?",
                (new_name, new_addr, new_info, new_active, branch_id),
            )
            if name is not None and new_name != row["name"]:
                await db.execute("UPDATE users SET branch = ? WHERE branch_id = ?", (new_name, branch_id))
                await db.execute("UPDATE attendance SET branch = ? WHERE branch = ?", (new_name, row["name"]))
                await db.execute("UPDATE branch_points SET branch = ? WHERE branch = ?", (new_name, row["name"]))
            await db.commit()
            return True
        except BaseException:
            await db.rollback()
            raise


async def log_audit_event(event_type: str, actor_id: int | None, branch_id: int | None,
                          payload_json: str, created_at: int) -> int:
    async with open_db() as db:
        cursor = await db.execute(
            "INSERT INTO audit_events (event_type, actor_id, branch_id, payload_json, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (event_type, actor_id, branch_id, payload_json, created_at),
        )
        await db.commit()
        return cursor.lastrowid


async def get_audit_events(event_type: str | None = None, branch_id: int | None = None, limit: int = 100):
    async with open_db() as db:
        async with db.execute(
            "SELECT * FROM audit_events "
            "WHERE (? IS NULL OR event_type = ?) AND (? IS NULL OR branch_id = ?) "
            "ORDER BY id DESC LIMIT ?",
            (event_type, event_type, branch_id, branch_id, limit),
        ) as cursor:
            return await cursor.fetchall()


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
