import asyncpg
import logging
import re
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytz

import smartlimits

logger = logging.getLogger(__name__)

MOSCOW = pytz.timezone("Europe/Moscow")

_pool: asyncpg.Pool | None = None

DEFAULT_CATEGORIES = [
    # (name, icon, type, sort_order)
    ("Продукты", "🛒", "expense", 10),
    ("Транспорт", "🚕", "expense", 20),
    ("Жильё/ЖКХ", "🏠", "expense", 30),
    ("Развлечения", "🎉", "expense", 40),
    ("Здоровье", "💊", "expense", 50),
    ("Одежда", "👕", "expense", 60),
    ("Связь/Интернет", "📱", "expense", 70),
    ("Кафе и рестораны", "☕", "expense", 80),
    ("Образование", "📚", "expense", 90),
    ("Путешествия", "✈️", "expense", 100),
    ("Подарки", "🎁", "expense", 110),
    ("Другое", "🔧", "expense", 120),
    ("Зарплата", "💵", "income", 10),
    ("Прочий доход", "💰", "income", 20),
]


async def init_db(database_url: str) -> None:
    global _pool
    _pool = await asyncpg.create_pool(database_url, min_size=1, max_size=5)
    await _create_tables()
    await _seed_default_categories()
    logger.info("База данных подключена")


async def close_db() -> None:
    global _pool
    if _pool:
        await _pool.close()
        _pool = None


async def _create_tables() -> None:
    async with _pool.acquire() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                telegram_id      BIGINT PRIMARY KEY,
                username         TEXT,
                first_name       TEXT,
                is_allowed       BOOLEAN NOT NULL DEFAULT FALSE,
                reminder_hour    SMALLINT NOT NULL DEFAULT 21,
                reminder_enabled BOOLEAN NOT NULL DEFAULT TRUE,
                created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS categories (
                id          SERIAL PRIMARY KEY,
                telegram_id BIGINT REFERENCES users(telegram_id) ON DELETE CASCADE,
                name        TEXT NOT NULL,
                icon        TEXT NOT NULL DEFAULT '💰',
                type        TEXT NOT NULL DEFAULT 'expense' CHECK (type IN ('expense', 'income')),
                sort_order  SMALLINT NOT NULL DEFAULT 100,
                is_archived BOOLEAN NOT NULL DEFAULT FALSE,
                created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        await conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_categories_default_name
            ON categories(name) WHERE telegram_id IS NULL
        """)
        await conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_categories_user_name
            ON categories(telegram_id, name) WHERE telegram_id IS NOT NULL
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS transactions (
                id              BIGSERIAL PRIMARY KEY,
                telegram_id     BIGINT NOT NULL REFERENCES users(telegram_id) ON DELETE CASCADE,
                category_id     INT REFERENCES categories(id),
                type            TEXT NOT NULL DEFAULT 'expense' CHECK (type IN ('expense', 'income')),
                amount          NUMERIC(12, 2) NOT NULL CHECK (amount > 0),
                currency        TEXT NOT NULL DEFAULT 'RUB',
                description     TEXT,
                occurred_at     TIMESTAMPTZ NOT NULL,
                source          TEXT NOT NULL DEFAULT 'manual' CHECK (source IN ('manual', 'import')),
                bank            TEXT,
                raw_description TEXT,
                import_batch_id INT,
                import_hash     TEXT,
                reconciled      BOOLEAN NOT NULL DEFAULT FALSE,
                created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        await conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_tx_user_date
            ON transactions(telegram_id, occurred_at DESC)
        """)
        await conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_tx_user_category
            ON transactions(telegram_id, category_id)
        """)
        await conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_tx_import_hash
            ON transactions(telegram_id, import_hash) WHERE import_hash IS NOT NULL
        """)
        # Миграции: добавляем колонки если их ещё нет
        await conn.execute(
            "ALTER TABLE transactions ADD COLUMN IF NOT EXISTS is_oneoff BOOLEAN NOT NULL DEFAULT FALSE"
        )
        await conn.execute(
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS oneoff_threshold NUMERIC(12,2) NOT NULL DEFAULT 10000"
        )
        await conn.execute(
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS own_phones TEXT NOT NULL DEFAULT ''"
        )
        await conn.execute(
            "ALTER TABLE transactions ADD COLUMN IF NOT EXISTS is_transfer BOOLEAN NOT NULL DEFAULT FALSE"
        )
        await conn.execute(
            # Ставится при импорте, когда категорию угадать не удалось и запись
            # легла в «Другое». Разбор в боте (/sort) группирует такие записи по
            # описанию, чтобы одно решение закрывало сразу всю группу.
            "ALTER TABLE transactions ADD COLUMN IF NOT EXISTS needs_category BOOLEAN NOT NULL DEFAULT FALSE"
        )
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS budgets (
                id          SERIAL PRIMARY KEY,
                telegram_id BIGINT NOT NULL REFERENCES users(telegram_id) ON DELETE CASCADE,
                category_id INT NOT NULL REFERENCES categories(id) ON DELETE CASCADE,
                amount      NUMERIC(12, 2) NOT NULL CHECK (amount > 0),
                period      TEXT NOT NULL DEFAULT 'monthly' CHECK (period IN ('monthly')),
                created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                UNIQUE (telegram_id, category_id, period)
            )
        """)
        # только после CREATE TABLE budgets: на пустой базе ALTER до создания
        # таблицы валился с UndefinedTableError и приложение не стартовало
        await conn.execute("""
            ALTER TABLE budgets ADD COLUMN IF NOT EXISTS mode TEXT NOT NULL DEFAULT 'manual'
            CHECK (mode IN ('manual', 'auto'))
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS limit_alerts (
                telegram_id BIGINT NOT NULL REFERENCES users(telegram_id) ON DELETE CASCADE,
                category_id INT NOT NULL REFERENCES categories(id) ON DELETE CASCADE,
                month       TEXT NOT NULL,
                kind        TEXT NOT NULL CHECK (kind IN ('forecast', 'exceeded')),
                created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (telegram_id, category_id, month, kind)
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS no_spend_days (
                telegram_id BIGINT NOT NULL REFERENCES users(telegram_id) ON DELETE CASCADE,
                day         DATE NOT NULL,
                created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (telegram_id, day)
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS import_batches (
                id              SERIAL PRIMARY KEY,
                telegram_id     BIGINT NOT NULL REFERENCES users(telegram_id) ON DELETE CASCADE,
                bank            TEXT NOT NULL,
                filename        TEXT,
                total_rows      INT NOT NULL DEFAULT 0,
                imported_rows   INT NOT NULL DEFAULT 0,
                reconciled_rows INT NOT NULL DEFAULT 0,
                duplicate_rows  INT NOT NULL DEFAULT 0,
                review_rows     INT NOT NULL DEFAULT 0,
                created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS category_memory (
                telegram_id BIGINT NOT NULL REFERENCES users(telegram_id) ON DELETE CASCADE,
                phrase      TEXT NOT NULL,
                category_id INT NOT NULL REFERENCES categories(id) ON DELETE CASCADE,
                uses        INT NOT NULL DEFAULT 1,
                updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (telegram_id, phrase)
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS goals (
                id            SERIAL PRIMARY KEY,
                telegram_id   BIGINT NOT NULL REFERENCES users(telegram_id) ON DELETE CASCADE,
                name          TEXT NOT NULL,
                icon          TEXT NOT NULL DEFAULT '🎯',
                target_amount NUMERIC(12, 2) NOT NULL CHECK (target_amount > 0),
                target_date   DATE,
                is_completed  BOOLEAN NOT NULL DEFAULT FALSE,
                completed_at  TIMESTAMPTZ,
                is_archived   BOOLEAN NOT NULL DEFAULT FALSE,
                created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                UNIQUE (telegram_id, name)
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS goal_contributions (
                id         SERIAL PRIMARY KEY,
                goal_id    INT NOT NULL REFERENCES goals(id) ON DELETE CASCADE,
                amount     NUMERIC(12, 2) NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)


async def _seed_default_categories() -> None:
    async with _pool.acquire() as conn:
        for name, icon, type_, sort_order in DEFAULT_CATEGORIES:
            await conn.execute("""
                INSERT INTO categories (telegram_id, name, icon, type, sort_order)
                VALUES (NULL, $1, $2, $3, $4)
                ON CONFLICT (name) WHERE telegram_id IS NULL DO NOTHING
            """, name, icon, type_, sort_order)


# ---------- users ----------

async def ensure_user(telegram_id: int, username: str | None, first_name: str | None) -> None:
    async with _pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO users (telegram_id, username, first_name)
            VALUES ($1, $2, $3)
            ON CONFLICT (telegram_id) DO UPDATE
                SET username = EXCLUDED.username,
                    first_name = EXCLUDED.first_name
                WHERE users.username IS DISTINCT FROM EXCLUDED.username
                   OR users.first_name IS DISTINCT FROM EXCLUDED.first_name
        """, telegram_id, username, first_name)


async def is_allowed(telegram_id: int) -> bool:
    async with _pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT is_allowed FROM users WHERE telegram_id = $1", telegram_id
        )
        return bool(row and row["is_allowed"])


async def grant_access(telegram_id: int) -> None:
    async with _pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO users (telegram_id, is_allowed)
            VALUES ($1, TRUE)
            ON CONFLICT (telegram_id) DO UPDATE SET is_allowed = TRUE
        """, telegram_id)


async def revoke_access(telegram_id: int) -> None:
    async with _pool.acquire() as conn:
        await conn.execute(
            "UPDATE users SET is_allowed = FALSE WHERE telegram_id = $1", telegram_id
        )


async def get_allowed_users() -> list[dict]:
    async with _pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT telegram_id, username FROM users WHERE is_allowed = TRUE ORDER BY telegram_id"
        )
        return [{"id": r["telegram_id"], "username": r["username"]} for r in rows]


async def get_user_by_username(username: str) -> int | None:
    async with _pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT telegram_id FROM users WHERE LOWER(username) = LOWER($1)", username
        )
        return row["telegram_id"] if row else None


async def get_user_settings(telegram_id: int) -> dict:
    async with _pool.acquire() as conn:
        row = await conn.fetchrow("""
            SELECT oneoff_threshold, reminder_enabled, reminder_hour, own_phones
            FROM users WHERE telegram_id = $1
        """, telegram_id)
        if not row:
            return {"oneoff_threshold": 10000, "reminder_enabled": True,
                    "reminder_hour": 21, "own_phones": ""}
        return dict(row)


async def update_user_settings(
    telegram_id: int,
    oneoff_threshold=None,
    reminder_enabled: bool | None = None,
    own_phones: str | None = None,
) -> None:
    async with _pool.acquire() as conn:
        if oneoff_threshold is not None:
            await conn.execute(
                "UPDATE users SET oneoff_threshold = $1 WHERE telegram_id = $2",
                oneoff_threshold, telegram_id,
            )
        if reminder_enabled is not None:
            await conn.execute(
                "UPDATE users SET reminder_enabled = $1 WHERE telegram_id = $2",
                reminder_enabled, telegram_id,
            )
        if own_phones is not None:
            await conn.execute(
                "UPDATE users SET own_phones = $1 WHERE telegram_id = $2",
                own_phones, telegram_id,
            )


def parse_own_phones(raw: str | None) -> set[str]:
    """Строка настроек «+7 996 593-36-13, 79991234567» -> {'79965933613', ...}."""
    from parsers.identity import normalize_phone
    if not raw:
        return set()
    phones = {normalize_phone(part) for part in re.split(r"[,;\n]+", raw)}
    return {p for p in phones if len(p) >= 10}


async def get_reminder_candidates(admin_id: int = 0) -> list[int]:
    """telegram_id пользователей, которым можно слать вечернее напоминание.

    Админ из ADMIN_ID входит сюда, даже если в whitelist его нет: доступ у него
    по переменной окружения, и is_allowed в базе обычно FALSE. Раньше из-за
    этого главный пользователь бота мог не получать напоминаний вовсе."""
    async with _pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT telegram_id FROM users
            WHERE reminder_enabled = TRUE AND (is_allowed = TRUE OR telegram_id = $1)
        """, admin_id)
        return [r["telegram_id"] for r in rows]


# ---------- categories ----------

async def get_categories(telegram_id: int, type_: str | None = None) -> list[dict]:
    async with _pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT id, telegram_id, name, icon, type, sort_order
            FROM categories
            WHERE (telegram_id = $1 OR telegram_id IS NULL)
              AND is_archived = FALSE
              AND ($2::text IS NULL OR type = $2)
            ORDER BY sort_order, name
        """, telegram_id, type_)
        return [dict(r) for r in rows]


async def find_category_by_name(telegram_id: int, name: str) -> dict | None:
    """Ищет категорию по имени (без учёта регистра); своя категория пользователя приоритетнее дефолтной."""
    async with _pool.acquire() as conn:
        row = await conn.fetchrow("""
            SELECT id, telegram_id, name, icon, type
            FROM categories
            WHERE (telegram_id = $1 OR telegram_id IS NULL)
              AND is_archived = FALSE
              AND LOWER(name) = LOWER($2)
            ORDER BY telegram_id NULLS LAST
            LIMIT 1
        """, telegram_id, name)
        return dict(row) if row else None


async def get_category(category_id: int) -> dict | None:
    async with _pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id, telegram_id, name, icon, type FROM categories WHERE id = $1", category_id
        )
        return dict(row) if row else None


async def add_category(telegram_id: int, name: str, icon: str, type_: str) -> dict | None:
    """Добавляет пользовательскую категорию. Возвращает None если имя уже занято."""
    async with _pool.acquire() as conn:
        row = await conn.fetchrow("""
            INSERT INTO categories (telegram_id, name, icon, type, sort_order)
            VALUES ($1, $2, $3, $4, 200)
            ON CONFLICT (telegram_id, name) WHERE telegram_id IS NOT NULL DO NOTHING
            RETURNING id, name, icon, type
        """, telegram_id, name, icon, type_)
        return dict(row) if row else None


# ---------- память категорий (автокатегоризация) ----------

_WORD_RE = re.compile(r"[а-яёa-z0-9]+")


def _normalize_phrase(text: str) -> tuple[str, list[str]]:
    """«Такси до дома» → ("такси до дома", ["такси", "до", "дома"])."""
    tokens = _WORD_RE.findall(text.lower().replace("ё", "е"))
    return " ".join(tokens), tokens


async def remember_category(telegram_id: int, description: str, category_id: int) -> None:
    """Запоминает выбор категории для фразы — следующий раз угадаем без ИИ."""
    phrase, _ = _normalize_phrase(description)
    if not phrase:
        return
    async with _pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO category_memory (telegram_id, phrase, category_id)
            VALUES ($1, $2, $3)
            ON CONFLICT (telegram_id, phrase) DO UPDATE
                SET category_id = EXCLUDED.category_id,
                    uses = category_memory.uses + 1,
                    updated_at = NOW()
        """, telegram_id, phrase, category_id)


# Слово считается «шумным», если встречается в такой доле фраз памяти: оно
# ничего не различает. На реальных данных это оказались moscow (26% фраз),
# «перевод», «сбп», «получатель», «через», moskva — из-за них «Moskva Metro
# Moskva» совпадало с «gost win moskva» и уезжало в Продукты вместе с
# каршерингом и самокатами.
_NOISE_SHARE = 0.10
_NOISE_MIN_PHRASES = 3


def _noise_words(phrases: list[str]) -> set[str]:
    counts: dict[str, int] = {}
    for phrase in phrases:
        for word in {w for w in phrase.split() if len(w) >= 3}:
            counts[word] = counts.get(word, 0) + 1
    limit = max(_NOISE_MIN_PHRASES, int(len(phrases) * _NOISE_SHARE))
    return {word for word, n in counts.items() if n >= limit}


async def recall_category(telegram_id: int, description: str, type_: str) -> dict | None:
    """Ищет категорию по прошлым выборам: сначала точная фраза, иначе
    пересечение по ЗНАЧАЩИМ словам («пятёрочка» найдёт другую пятёрочку,
    а общий для всех «moscow» — не повод считать операции похожими)."""
    phrase, tokens = _normalize_phrase(description)
    if not phrase:
        return None
    words = [t for t in tokens if len(t) >= 3]
    async with _pool.acquire() as conn:
        row = await conn.fetchrow("""
            SELECT c.id, c.name, c.icon
            FROM category_memory m
            JOIN categories c ON c.id = m.category_id
            WHERE m.telegram_id = $1 AND c.type = $2 AND m.phrase = $3
            ORDER BY m.uses DESC, m.updated_at DESC
            LIMIT 1
        """, telegram_id, type_, phrase)
        if row:
            return dict(row)
        if not words:
            return None

        candidates = await conn.fetch("""
            SELECT c.id, c.name, c.icon, m.phrase, m.uses
            FROM category_memory m
            JOIN categories c ON c.id = m.category_id
            WHERE m.telegram_id = $1 AND c.type = $2
              AND string_to_array(m.phrase, ' ') && $3::text[]
        """, telegram_id, type_, words)
        if not candidates:
            return None
        all_phrases = [r["phrase"] for r in await conn.fetch(
            "SELECT phrase FROM category_memory WHERE telegram_id = $1", telegram_id)]

    noise = _noise_words(all_phrases)
    mine = {w for w in words if w not in noise}

    def score(cand) -> int:
        """Сколько значащих слов общего — шумные не считаем."""
        return len(mine & {w for w in cand["phrase"].split() if len(w) >= 3})

    best = max(candidates, key=lambda c: (score(c), c["uses"]))
    if not score(best):
        return None
    return {"id": best["id"], "name": best["name"], "icon": best["icon"]}


# ---------- transactions ----------

async def add_transaction(
    telegram_id: int,
    category_id: int | None,
    type_: str,
    amount,
    description: str | None,
    occurred_at: datetime,
    source: str = "manual",
) -> int:
    async with _pool.acquire() as conn:
        row = await conn.fetchrow("""
            INSERT INTO transactions (telegram_id, category_id, type, amount, description, occurred_at, source)
            VALUES ($1, $2, $3, $4, $5, $6, $7)
            RETURNING id
        """, telegram_id, category_id, type_, amount, description, occurred_at, source)
        return row["id"]


async def get_transactions_between(telegram_id: int, start: datetime, end: datetime) -> list[dict]:
    async with _pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT t.id, t.type, t.amount, t.description, t.occurred_at, t.source,
                   t.is_transfer,
                   c.name AS category_name, c.icon AS category_icon
            FROM transactions t
            LEFT JOIN categories c ON c.id = t.category_id
            WHERE t.telegram_id = $1 AND t.occurred_at >= $2 AND t.occurred_at < $3
            ORDER BY t.occurred_at DESC
        """, telegram_id, start, end)
        return [dict(r) for r in rows]


async def get_category_breakdown(telegram_id: int, start: datetime, end: datetime, type_: str = "expense") -> list[dict]:
    async with _pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT c.id AS category_id, c.name, c.icon, COALESCE(SUM(t.amount), 0) AS total
            FROM transactions t
            JOIN categories c ON c.id = t.category_id
            WHERE t.telegram_id = $1 AND t.type = $2 AND t.occurred_at >= $3 AND t.occurred_at < $4
              AND NOT t.is_transfer
            GROUP BY c.id, c.name, c.icon
            ORDER BY total DESC
        """, telegram_id, type_, start, end)
        return [dict(r) for r in rows]


async def has_transactions_between(telegram_id: int, start: datetime, end: datetime) -> bool:
    async with _pool.acquire() as conn:
        row = await conn.fetchrow("""
            SELECT EXISTS(
                SELECT 1 FROM transactions
                WHERE telegram_id = $1 AND occurred_at >= $2 AND occurred_at < $3
            ) AS found
        """, telegram_id, start, end)
        return bool(row["found"])


async def get_transaction(telegram_id: int, transaction_id: int) -> dict | None:
    async with _pool.acquire() as conn:
        row = await conn.fetchrow("""
            SELECT t.id, t.type, t.amount, t.description, t.occurred_at,
                   c.name AS category_name, c.icon AS category_icon
            FROM transactions t
            LEFT JOIN categories c ON c.id = t.category_id
            WHERE t.id = $1 AND t.telegram_id = $2
        """, transaction_id, telegram_id)
        return dict(row) if row else None


async def get_last_manual_transaction(telegram_id: int) -> dict | None:
    async with _pool.acquire() as conn:
        row = await conn.fetchrow("""
            SELECT id, type, amount, description, category_id
            FROM transactions
            WHERE telegram_id = $1 AND source = 'manual'
            ORDER BY created_at DESC
            LIMIT 1
        """, telegram_id)
        return dict(row) if row else None


async def delete_transaction(telegram_id: int, transaction_id: int) -> bool:
    async with _pool.acquire() as conn:
        result = await conn.execute(
            "DELETE FROM transactions WHERE id = $1 AND telegram_id = $2",
            transaction_id, telegram_id,
        )
        return result != "DELETE 0"


async def get_transactions_page(
    telegram_id: int,
    start: datetime,
    end: datetime,
    category_id: int | None = None,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[dict], int]:
    """Страница истории операций + общее число записей под фильтром."""
    async with _pool.acquire() as conn:
        where = "t.telegram_id = $1 AND t.occurred_at >= $2 AND t.occurred_at < $3"
        args: list = [telegram_id, start, end]
        if category_id is not None:
            args.append(category_id)
            where += f" AND t.category_id = ${len(args)}"
        total = await conn.fetchval(
            f"SELECT COUNT(*) FROM transactions t WHERE {where}", *args
        )
        args += [limit, offset]
        rows = await conn.fetch(f"""
            SELECT t.id, t.type, t.amount, t.description, t.occurred_at, t.source,
                   t.is_oneoff, t.is_transfer, t.category_id,
                   c.name AS category_name, c.icon AS category_icon
            FROM transactions t
            LEFT JOIN categories c ON c.id = t.category_id
            WHERE {where}
            ORDER BY t.occurred_at DESC, t.id DESC
            LIMIT ${len(args) - 1} OFFSET ${len(args)}
        """, *args)
        return [dict(r) for r in rows], total


async def update_transaction_category(telegram_id: int, transaction_id: int, category_id: int) -> bool:
    async with _pool.acquire() as conn:
        result = await conn.execute("""
            UPDATE transactions SET category_id = $3
            WHERE id = $1 AND telegram_id = $2
        """, transaction_id, telegram_id, category_id)
        return result != "UPDATE 0"


async def count_same_description(
    telegram_id: int, description: str, type_: str, category_id: int
) -> tuple[int, Decimal]:
    """Сколько ЕЩЁ записей с тем же описанием лежат в другой категории.
    По ним предлагается исправить всё разом: одна и та же «Moskva Metro Moskva»
    легко расползается по категориям, если ИИ угадывал её по-разному."""
    if not description:
        return 0, Decimal(0)
    async with _pool.acquire() as conn:
        row = await conn.fetchrow("""
            SELECT COUNT(*) AS cnt, COALESCE(SUM(amount), 0) AS total
            FROM transactions
            WHERE telegram_id = $1 AND description = $2 AND type = $3
              AND NOT is_transfer
              AND (category_id IS DISTINCT FROM $4)
        """, telegram_id, description, type_, category_id)
        return row["cnt"], row["total"]


async def apply_category_to_description(
    telegram_id: int, description: str, type_: str, category_id: int
) -> tuple[int, Decimal]:
    """Ставит категорию ВСЕМ записям с таким описанием — в отличие от
    assign_category_to_group, которая трогает только неразобранные.
    Нужна при ручном исправлении: ИИ мог уверенно, но неверно разложить
    одно и то же описание по разным категориям."""
    if not description:
        return 0, Decimal(0)
    async with _pool.acquire() as conn:
        rows = await conn.fetch("""
            UPDATE transactions
            SET category_id = $4, needs_category = FALSE
            WHERE telegram_id = $1 AND description = $2 AND type = $3
              AND NOT is_transfer
              AND (category_id IS DISTINCT FROM $4 OR needs_category)
            RETURNING amount
        """, telegram_id, description, type_, category_id)
    await remember_category(telegram_id, description, category_id)
    return len(rows), sum((r["amount"] for r in rows), Decimal(0))


async def set_transaction_transfer(telegram_id: int, transaction_id: int, is_transfer: bool) -> bool:
    """Пометить запись переводом между своими счетами (или снять пометку).
    Такие записи остаются в истории, но выпадают из сумм, категорий и лимитов."""
    async with _pool.acquire() as conn:
        result = await conn.execute("""
            UPDATE transactions SET is_transfer = $3
            WHERE id = $1 AND telegram_id = $2
        """, transaction_id, telegram_id, is_transfer)
        return result != "UPDATE 0"


async def set_transaction_oneoff(telegram_id: int, transaction_id: int, is_oneoff: bool) -> bool:
    async with _pool.acquire() as conn:
        result = await conn.execute("""
            UPDATE transactions SET is_oneoff = $3
            WHERE id = $1 AND telegram_id = $2
        """, transaction_id, telegram_id, is_oneoff)
        return result != "UPDATE 0"


# ---------- импорт выписок ----------

async def create_import_batch(telegram_id: int, bank: str, filename: str | None) -> int:
    async with _pool.acquire() as conn:
        row = await conn.fetchrow("""
            INSERT INTO import_batches (telegram_id, bank, filename)
            VALUES ($1, $2, $3)
            RETURNING id
        """, telegram_id, bank, filename)
        return row["id"]


async def finalize_import_batch(
    batch_id: int, total: int, imported: int, reconciled: int, duplicate: int, review: int,
) -> None:
    async with _pool.acquire() as conn:
        await conn.execute("""
            UPDATE import_batches
            SET total_rows = $2, imported_rows = $3, reconciled_rows = $4,
                duplicate_rows = $5, review_rows = $6
            WHERE id = $1
        """, batch_id, total, imported, reconciled, duplicate, review)


async def import_hash_exists(telegram_id: int, import_hash: str) -> bool:
    """Эта же операция уже импортирована раньше (совпал хэш строки выписки)."""
    async with _pool.acquire() as conn:
        return bool(await conn.fetchval("""
            SELECT EXISTS(
                SELECT 1 FROM transactions
                WHERE telegram_id = $1 AND import_hash = $2
            )
        """, telegram_id, import_hash))


async def find_reconcile_candidates(
    telegram_id: int, type_: str, amount, occurred_at: datetime,
) -> list[dict]:
    """Ручные ещё не сверенные записи с той же суммой в пределах ±1 дня —
    кандидаты на сверку со строкой выписки.

    Важно, что берутся ТОЛЬКО source='manual' и NOT reconciled:
      * импортированные строки сюда не попадают — их дубли ловит import_hash,
        иначе две одинаковые покупки за день схлопывались бы в одну;
      * уже сверенная ручная запись не может поглотить вторую строку выписки.
    """
    async with _pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT id, source, bank, occurred_at, description
            FROM transactions
            WHERE telegram_id = $1 AND type = $2 AND amount = $3
              AND source = 'manual' AND NOT reconciled
              AND occurred_at >= $4::timestamptz - INTERVAL '1 day'
              AND occurred_at <  $4::timestamptz + INTERVAL '1 day'
            ORDER BY occurred_at
        """, telegram_id, type_, amount, occurred_at)
        return [dict(r) for r in rows]


async def add_imported_transaction(
    telegram_id: int,
    category_id: int | None,
    type_: str,
    amount,
    description: str | None,
    occurred_at: datetime,
    bank: str,
    raw_description: str,
    import_batch_id: int,
    import_hash: str,
    is_transfer: bool = False,
    needs_category: bool = False,
) -> int | None:
    """Пишет строку выписки как новую транзакцию. None — если такая же уже
    импортирована раньше (сработал уникальный индекс по import_hash)."""
    async with _pool.acquire() as conn:
        row = await conn.fetchrow("""
            INSERT INTO transactions (
                telegram_id, category_id, type, amount, description, occurred_at,
                source, bank, raw_description, import_batch_id, import_hash,
                is_transfer, needs_category
            )
            VALUES ($1, $2, $3, $4, $5, $6, 'import', $7, $8, $9, $10, $11, $12)
            ON CONFLICT (telegram_id, import_hash) WHERE import_hash IS NOT NULL DO NOTHING
            RETURNING id
        """, telegram_id, category_id, type_, amount, description, occurred_at,
             bank, raw_description, import_batch_id, import_hash, is_transfer,
             needs_category)
        return row["id"] if row else None


async def count_category_groups(telegram_id: int) -> int:
    """Сколько групп ждёт разбора. Группа — одно описание одного типа."""
    async with _pool.acquire() as conn:
        return await conn.fetchval("""
            SELECT COUNT(*) FROM (
                SELECT 1 FROM transactions
                WHERE telegram_id = $1 AND needs_category AND NOT is_transfer
                  AND description IS NOT NULL AND description <> ''
                GROUP BY description, type
            ) g
        """, telegram_id)


async def get_category_groups(telegram_id: int, limit: int = 100) -> list[dict]:
    """Группы записей без разобранной категории, самые весомые — первыми.
    Сортировка по сумме, а не по количеству: десять решений по крупным
    группам закрывают почти все деньги, а мелочь можно не трогать вовсе."""
    async with _pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT description, type, COUNT(*) AS cnt, SUM(amount) AS total,
                   MIN(occurred_at) AS first_at, MAX(occurred_at) AS last_at
            FROM transactions
            WHERE telegram_id = $1 AND needs_category AND NOT is_transfer
              AND description IS NOT NULL AND description <> ''
            GROUP BY description, type
            ORDER BY SUM(amount) DESC, COUNT(*) DESC
            LIMIT $2
        """, telegram_id, limit)
        return [dict(r) for r in rows]


async def assign_category_to_group(
    telegram_id: int, description: str, type_: str, category_id: int,
    remember: bool = True,
) -> tuple[int, Decimal]:
    """Ставит категорию всем записям группы разом и снимает признак разбора.
    Возвращает сколько записей затронуто и на какую сумму.

    Выбор сразу уходит в память категорий: это ручное решение пользователя,
    самый ценный сигнал, и следующий импорт таких же описаний обойдётся без ИИ.
    Запись в память сделана здесь, а не в боте, чтобы её нельзя было забыть
    в одном из мест вызова.
    remember=False — только для догадок ИИ («🤖 Разложить ИИ» в /sort):
    память — это решения человека, машинная ошибка в ней самоподкреплялась бы."""
    async with _pool.acquire() as conn:
        rows = await conn.fetch("""
            UPDATE transactions SET category_id = $4, needs_category = FALSE
            WHERE telegram_id = $1 AND description = $2 AND type = $3
              AND needs_category AND NOT is_transfer
            RETURNING amount
        """, telegram_id, description, type_, category_id)
    if remember:
        await remember_category(telegram_id, description, category_id)
    return len(rows), sum((r["amount"] for r in rows), Decimal(0))


async def skip_category_group(telegram_id: int, description: str, type_: str) -> int:
    """Оставляет группе текущую категорию и убирает её из разбора."""
    async with _pool.acquire() as conn:
        rows = await conn.fetch("""
            UPDATE transactions SET needs_category = FALSE
            WHERE telegram_id = $1 AND description = $2 AND type = $3
              AND needs_category
            RETURNING id
        """, telegram_id, description, type_)
        return len(rows)


async def reconcile_transaction(
    telegram_id: int, transaction_id: int, bank: str, raw_description: str,
    import_hash: str | None = None,
) -> bool:
    """Помечает уже существующую ручную запись как подтверждённую выпиской —
    вместо того чтобы создавать дубликат. Хэш строки выписки записывается сюда же,
    иначе повторный импорт того же файла создал бы эту операцию заново."""
    async with _pool.acquire() as conn:
        result = await conn.execute("""
            UPDATE transactions
            SET reconciled = TRUE, bank = $3, raw_description = $4,
                import_hash = COALESCE(import_hash, $5)
            WHERE id = $1 AND telegram_id = $2
        """, transaction_id, telegram_id, bank, raw_description, import_hash)
        return result != "UPDATE 0"


async def get_daily_totals(telegram_id: int, start: datetime, end: datetime) -> list[dict]:
    """Расходы и доходы по дням (дата в московском времени)."""
    async with _pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT (occurred_at AT TIME ZONE 'Europe/Moscow')::date AS day,
                   COALESCE(SUM(amount) FILTER (WHERE type = 'expense'), 0) AS expense,
                   COALESCE(SUM(amount) FILTER (WHERE type = 'income'), 0) AS income
            FROM transactions
            WHERE telegram_id = $1 AND occurred_at >= $2 AND occurred_at < $3
              AND NOT is_transfer
            GROUP BY day
            ORDER BY day
        """, telegram_id, start, end)
        return [
            {"date": r["day"].isoformat(), "expense": r["expense"], "income": r["income"]}
            for r in rows
        ]


async def get_top_expenses(telegram_id: int, start: datetime, end: datetime, limit: int = 5) -> list[dict]:
    """Крупнейшие траты за период."""
    async with _pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT t.id, t.amount, t.description, t.occurred_at, t.is_oneoff,
                   c.name AS category_name, c.icon AS category_icon
            FROM transactions t
            LEFT JOIN categories c ON c.id = t.category_id
            WHERE t.telegram_id = $1 AND t.type = 'expense'
              AND t.occurred_at >= $2 AND t.occurred_at < $3
              AND NOT t.is_transfer
            ORDER BY t.amount DESC, t.occurred_at DESC
            LIMIT $4
        """, telegram_id, start, end, limit)
        return [dict(r) for r in rows]


async def get_totals(telegram_id: int, start: datetime, end: datetime) -> dict:
    """Суммы расходов и доходов за период."""
    async with _pool.acquire() as conn:
        row = await conn.fetchrow("""
            SELECT
                COALESCE(SUM(amount) FILTER (WHERE type = 'expense'), 0) AS expense,
                COALESCE(SUM(amount) FILTER (WHERE type = 'income'), 0) AS income,
                COALESCE(SUM(amount) FILTER (WHERE type = 'expense' AND is_oneoff), 0) AS expense_oneoff
            FROM transactions
            WHERE telegram_id = $1 AND occurred_at >= $2 AND occurred_at < $3
              AND NOT is_transfer
        """, telegram_id, start, end)
        return {
            "expense": row["expense"],
            "income": row["income"],
            "expense_oneoff": row["expense_oneoff"],
        }


# ---------- budgets ----------

async def set_budget(telegram_id: int, category_id: int, amount, mode: str = "manual") -> None:
    async with _pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO budgets (telegram_id, category_id, amount, mode)
            VALUES ($1, $2, $3, $4)
            ON CONFLICT (telegram_id, category_id, period)
            DO UPDATE SET amount = EXCLUDED.amount, mode = EXCLUDED.mode
        """, telegram_id, category_id, amount, mode)


async def set_budget_mode(telegram_id: int, category_id: int, mode: str) -> bool:
    async with _pool.acquire() as conn:
        result = await conn.execute("""
            UPDATE budgets SET mode = $3
            WHERE telegram_id = $1 AND category_id = $2
        """, telegram_id, category_id, mode)
        return result != "UPDATE 0"


async def get_budgets(telegram_id: int) -> list[dict]:
    async with _pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT b.category_id, b.amount, b.mode, c.name, c.icon
            FROM budgets b
            JOIN categories c ON c.id = b.category_id
            WHERE b.telegram_id = $1
            ORDER BY c.name
        """, telegram_id)
        return [dict(r) for r in rows]


async def get_tracking_days(telegram_id: int) -> float:
    """Сколько дней ведётся учёт (от первой записи)."""
    async with _pool.acquire() as conn:
        span = await conn.fetchval("""
            SELECT EXTRACT(EPOCH FROM (NOW() - MIN(occurred_at))) / 86400.0
            FROM transactions WHERE telegram_id = $1
        """, telegram_id)
        return float(span) if span is not None else 0.0


async def count_expenses_since(telegram_id: int, since: datetime) -> int:
    """Сколько трат записано начиная с момента — мера того, ведётся ли учёт вообще."""
    async with _pool.acquire() as conn:
        return int(await conn.fetchval("""
            SELECT COUNT(*) FROM transactions
            WHERE telegram_id = $1 AND type = 'expense' AND occurred_at >= $2
              AND NOT is_transfer
        """, telegram_id, since))


async def get_spend_rates(telegram_id: int) -> list[dict]:
    """Оценка месячных трат по категориям: темп за последние 90 дней (без разовых),
    приведённый к месяцу.

    Окно короче 90 дней, если учёт ведётся недавно или прерывался: темп
    считается только по последнему непрерывному отрезку записей
    (smartlimits.rate_window_start). window_days — длина окна в днях:
    по ней видно, насколько оценке можно верить."""
    now = datetime.now(MOSCOW)
    async with _pool.acquire() as conn:
        first_at = await conn.fetchval(
            "SELECT MIN(occurred_at) FROM transactions WHERE telegram_id = $1", telegram_id
        )
        if first_at is None:
            return []
        window_start = max(now.date() - timedelta(days=90), first_at.astimezone(MOSCOW).date())
        record_days = [r["day"] for r in await conn.fetch("""
            SELECT DISTINCT (occurred_at AT TIME ZONE 'Europe/Moscow')::date AS day
            FROM transactions
            WHERE telegram_id = $1 AND occurred_at >= $2
            ORDER BY day
        """, telegram_id, _moscow_midnight(window_start))]
        start = _moscow_midnight(smartlimits.rate_window_start(record_days, window_start))
        days = max(1.0, (now - start).total_seconds() / 86400.0)
        rows = await conn.fetch("""
            SELECT c.id AS category_id, c.name, c.icon, SUM(t.amount) AS total
            FROM transactions t
            JOIN categories c ON c.id = t.category_id
            WHERE t.telegram_id = $1 AND t.type = 'expense' AND NOT t.is_oneoff
              AND NOT t.is_transfer
              AND t.occurred_at >= $2
            GROUP BY c.id, c.name, c.icon
            ORDER BY total DESC
        """, telegram_id, start)
        return [
            {**dict(r), "monthly_est": float(r["total"]) * 30.44 / days, "window_days": days}
            for r in rows
        ]


def _moscow_midnight(day: date) -> datetime:
    return MOSCOW.localize(datetime(day.year, day.month, day.day))


async def delete_budget(telegram_id: int, category_id: int) -> bool:
    async with _pool.acquire() as conn:
        result = await conn.execute(
            "DELETE FROM budgets WHERE telegram_id = $1 AND category_id = $2",
            telegram_id, category_id,
        )
        return result != "DELETE 0"


async def get_budget_progress(telegram_id: int, start: datetime, end: datetime) -> list[dict]:
    async with _pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT c.id AS category_id, c.name, c.icon, b.amount AS budget, b.mode,
                   COALESCE(SUM(t.amount), 0) AS spent,
                   COALESCE(SUM(t.amount) FILTER (WHERE t.is_oneoff), 0) AS spent_oneoff
            FROM budgets b
            JOIN categories c ON c.id = b.category_id
            LEFT JOIN transactions t ON t.category_id = b.category_id
                AND t.telegram_id = b.telegram_id
                AND t.type = 'expense'
                AND NOT t.is_transfer
                AND t.occurred_at >= $2 AND t.occurred_at < $3
            WHERE b.telegram_id = $1
            GROUP BY c.id, c.name, c.icon, b.amount, b.mode
            ORDER BY c.name
        """, telegram_id, start, end)
        return [dict(r) for r in rows]


async def get_users_with_budgets() -> list[dict]:
    async with _pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT DISTINCT b.telegram_id, u.is_allowed
            FROM budgets b
            JOIN users u ON u.telegram_id = b.telegram_id
        """)
        return [dict(r) for r in rows]


async def was_limit_alert_sent(telegram_id: int, category_id: int, month: str, kind: str) -> bool:
    async with _pool.acquire() as conn:
        row = await conn.fetchrow("""
            SELECT 1 FROM limit_alerts
            WHERE telegram_id = $1 AND category_id = $2 AND month = $3 AND kind = $4
        """, telegram_id, category_id, month, kind)
        return row is not None


async def mark_limit_alert_sent(telegram_id: int, category_id: int, month: str, kind: str) -> None:
    async with _pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO limit_alerts (telegram_id, category_id, month, kind)
            VALUES ($1, $2, $3, $4)
            ON CONFLICT DO NOTHING
        """, telegram_id, category_id, month, kind)


# ---------- no_spend_days ----------

async def mark_no_spend_day(telegram_id: int, day: date) -> None:
    async with _pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO no_spend_days (telegram_id, day)
            VALUES ($1, $2)
            ON CONFLICT (telegram_id, day) DO NOTHING
        """, telegram_id, day)


async def has_no_spend_checkin(telegram_id: int, day: date) -> bool:
    async with _pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT 1 FROM no_spend_days WHERE telegram_id = $1 AND day = $2", telegram_id, day
        )
        return row is not None


# ---------- goals (цели накопления) ----------
# Пополнение цели — виртуальная копилка: НЕ создаёт transactions, не влияет на
# расходы/лимиты/прогнозы. Накопленная сумма — SUM(goal_contributions), без
# отдельного current_amount, чтобы не было рассинхрона.

_GOALS_SELECT = """
    SELECT g.id, g.telegram_id, g.name, g.icon, g.target_amount, g.target_date,
           g.is_completed, g.is_archived, g.created_at,
           COALESCE(SUM(gc.amount), 0) AS saved
    FROM goals g
    LEFT JOIN goal_contributions gc ON gc.goal_id = g.id
"""


async def create_goal(
    telegram_id: int, name: str, target_amount, target_date: date | None, icon: str = "🎯",
) -> dict | None:
    """Создаёт цель. Возвращает None, если имя уже занято."""
    async with _pool.acquire() as conn:
        row = await conn.fetchrow("""
            INSERT INTO goals (telegram_id, name, icon, target_amount, target_date)
            VALUES ($1, $2, $3, $4, $5)
            ON CONFLICT (telegram_id, name) DO NOTHING
            RETURNING id, name, icon, target_amount, target_date
        """, telegram_id, name, icon, target_amount, target_date)
        return dict(row) if row else None


async def get_goals(telegram_id: int, include_archived: bool = False) -> list[dict]:
    async with _pool.acquire() as conn:
        clause = "" if include_archived else "AND g.is_archived = FALSE"
        rows = await conn.fetch(f"""
            {_GOALS_SELECT}
            WHERE g.telegram_id = $1 {clause}
            GROUP BY g.id
            ORDER BY g.is_completed, g.created_at
        """, telegram_id)
        return [dict(r) for r in rows]


async def get_goal(telegram_id: int, goal_id: int) -> dict | None:
    async with _pool.acquire() as conn:
        row = await conn.fetchrow(f"""
            {_GOALS_SELECT}
            WHERE g.telegram_id = $1 AND g.id = $2
            GROUP BY g.id
        """, telegram_id, goal_id)
        return dict(row) if row else None


async def find_goal_by_name(telegram_id: int, name: str) -> dict | None:
    async with _pool.acquire() as conn:
        row = await conn.fetchrow(f"""
            {_GOALS_SELECT}
            WHERE g.telegram_id = $1 AND LOWER(g.name) = LOWER($2) AND g.is_archived = FALSE
            GROUP BY g.id
        """, telegram_id, name)
        return dict(row) if row else None


async def add_goal_contribution(telegram_id: int, goal_id: int, amount) -> dict | None:
    """Пополняет (amount>0) или снимает (amount<0) копилку цели.
    Возвращает обновлённую цель с полями saved/just_completed, либо None если
    цель не найдена или снятие увело бы сумму ниже нуля."""
    async with _pool.acquire() as conn:
        async with conn.transaction():
            goal = await conn.fetchrow("""
                SELECT id, target_amount, is_completed, COALESCE(
                    (SELECT SUM(amount) FROM goal_contributions WHERE goal_id = goals.id), 0
                ) AS saved
                FROM goals WHERE telegram_id = $1 AND id = $2 AND is_archived = FALSE
                FOR UPDATE
            """, telegram_id, goal_id)
            if not goal:
                return None
            new_saved = goal["saved"] + amount
            if new_saved < 0:
                return None
            await conn.execute(
                "INSERT INTO goal_contributions (goal_id, amount) VALUES ($1, $2)",
                goal_id, amount,
            )
            just_completed = False
            if new_saved >= goal["target_amount"] and not goal["is_completed"]:
                await conn.execute(
                    "UPDATE goals SET is_completed = TRUE, completed_at = NOW() WHERE id = $1",
                    goal_id,
                )
                just_completed = True
            elif new_saved < goal["target_amount"] and goal["is_completed"]:
                await conn.execute(
                    "UPDATE goals SET is_completed = FALSE, completed_at = NULL WHERE id = $1",
                    goal_id,
                )
    result = await get_goal(telegram_id, goal_id)
    if result:
        result["just_completed"] = just_completed
    return result


async def update_goal(
    telegram_id: int, goal_id: int, *,
    name: str | None = None, icon: str | None = None,
    target_amount=None, target_date: date | None = ..., is_archived: bool | None = None,
) -> bool:
    """target_date=... (multiton-default) значит «не менять»; None — снять срок."""
    fields, values = [], []
    for col, val in [("name", name), ("icon", icon), ("target_amount", target_amount)]:
        if val is not None:
            values.append(val)
            fields.append(f"{col} = ${len(values)}")
    if target_date is not ...:
        values.append(target_date)
        fields.append(f"target_date = ${len(values)}")
    if is_archived is not None:
        values.append(is_archived)
        fields.append(f"is_archived = ${len(values)}")
    if not fields:
        return False
    values += [telegram_id, goal_id]
    async with _pool.acquire() as conn:
        result = await conn.execute(f"""
            UPDATE goals SET {', '.join(fields)}
            WHERE telegram_id = ${len(values) - 1} AND id = ${len(values)}
        """, *values)
        return result != "UPDATE 0"


async def delete_goal(telegram_id: int, goal_id: int) -> bool:
    async with _pool.acquire() as conn:
        result = await conn.execute(
            "DELETE FROM goals WHERE telegram_id = $1 AND id = $2", telegram_id, goal_id,
        )
        return result != "DELETE 0"


async def get_goal_contributions_between(telegram_id: int, start: datetime, end: datetime) -> list[dict]:
    """Сколько отложено/снято по каждой активной цели за период — для ИИ-разбора."""
    async with _pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT g.id, g.name, g.icon, g.target_amount, g.target_date,
                   COALESCE(SUM(gc.amount), 0) AS saved,
                   COALESCE(SUM(gc.amount) FILTER (
                       WHERE gc.created_at >= $2 AND gc.created_at < $3
                   ), 0) AS period_delta
            FROM goals g
            LEFT JOIN goal_contributions gc ON gc.goal_id = g.id
            WHERE g.telegram_id = $1 AND g.is_archived = FALSE
            GROUP BY g.id
            HAVING COALESCE(SUM(gc.amount) FILTER (
                WHERE gc.created_at >= $2 AND gc.created_at < $3
            ), 0) != 0 OR NOT g.is_completed
            ORDER BY g.created_at
        """, telegram_id, start, end)
        return [dict(r) for r in rows]
