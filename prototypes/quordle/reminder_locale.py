"""Чтение выбранного в Copilot языка без создания или изменения профиля."""

import asyncio
import re
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, closing
from pathlib import Path
from urllib.parse import urlsplit

import asyncpg

from prototypes.wordli.telegram_auth import MAX_TELEGRAM_USER_ID

LocaleReader = Callable[[int], Awaitable[str]]
ROOT = Path(__file__).resolve().parents[2]
GAME_DATABASE = "copilot_quordle"
RUNTIME_ROLE = "quordle_runtime"


def _locale(value: object) -> str:
    """Нормализует язык; неизвестное или пустое значение означает русский."""
    if not isinstance(value, str):
        return "ru"
    base = value.strip().lower().replace("_", "-").split("-", 1)[0]
    return base if base in {"ru", "en", "es", "uk"} else "ru"


def _check_user(user_id: int) -> None:
    """Отбрасывает некорректный идентификатор до чтения БД."""
    if type(user_id) is not int or not 0 < user_id <= MAX_TELEGRAM_USER_ID:
        raise ValueError("Неверный идентификатор пользователя.")


def locale_database_url(game_dsn: str, database: str) -> str:
    """Меняет только имя базы в уже проверенном игровом DSN."""
    if (
        not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", database)
        or database in {GAME_DATABASE, "postgres", "template0", "template1"}
        or database.endswith("_test")
    ):
        raise ValueError("Нужно имя основной БД Copilot для языка напоминаний.")
    parts = urlsplit(game_dsn)
    if (
        parts.scheme not in {"postgres", "postgresql"}
        or not parts.hostname or not parts.password
        or parts.username != RUNTIME_ROLE or parts.path != "/" + GAME_DATABASE
        or parts.fragment
        or parts.query and not re.fullmatch(
            r"sslmode=(disable|allow|prefer|require|verify-ca|verify-full)",
            parts.query,
        )
    ):
        raise ValueError("Нужна выделенная игровая роль КВОРДЛИ.")
    return parts._replace(path="/" + database).geturl()


async def _check_access(pool: asyncpg.Pool, database: str) -> None:
    """Проверяет адресата и минимальные права на два столбца пользователей."""
    async with pool.acquire() as conn:
        correct = await conn.fetchval(
            """
            select current_database() = $1 and current_user = $2
                and to_regclass('public.users') is not null
            """, database, RUNTIME_ROLE,
        )
        if not correct:
            raise RuntimeError("Не подтверждена БД или роль для чтения языка.")
        safe = await conn.fetchval(
            """
            select not (rolsuper or rolcreatedb or rolcreaterole or rolreplication
                    or rolbypassrls)
                and has_database_privilege(current_database(), 'CONNECT')
                and not has_database_privilege(current_database(), 'CREATE')
                and has_schema_privilege('public', 'USAGE')
                and not has_schema_privilege('public', 'CREATE')
                and has_column_privilege('public.users', 'user_id', 'SELECT')
                and has_column_privilege('public.users', 'locale', 'SELECT')
                and not has_table_privilege('public.users', 'SELECT,DELETE,TRUNCATE,TRIGGER')
                and not has_any_column_privilege('public.users', 'INSERT,UPDATE,REFERENCES')
                and not exists (
                    select 1 from pg_catalog.pg_attribute as a
                    where a.attrelid = 'public.users'::regclass and a.attnum > 0
                        and not a.attisdropped and a.attname not in ('user_id', 'locale')
                        and has_column_privilege(a.attrelid, a.attnum, 'SELECT')
                )
            from pg_catalog.pg_roles where rolname = current_user
            """
        )
        if not safe:
            raise RuntimeError("Не подтверждены минимальные права на язык.")


@asynccontextmanager
async def production_locale_reader(
    game_dsn: str, database: str,
) -> AsyncIterator[LocaleReader]:
    """Открывает единственное read-only подключение к основной БД Copilot."""
    dsn = locale_database_url(game_dsn, database)
    try:
        pool = await asyncpg.create_pool(
            dsn=dsn, min_size=1, max_size=1, timeout=5, command_timeout=3,
            server_settings={
                "default_transaction_read_only": "on",
                "search_path": "pg_catalog",
            },
        )
    except (OSError, TimeoutError, asyncpg.PostgresError):
        raise RuntimeError("Подключение к БД языка недоступно.") from None
    try:
        try:
            await _check_access(pool, database)
        except (OSError, TimeoutError, asyncpg.PostgresError):
            raise RuntimeError("Не удалось проверить права на язык.") from None

        async def read_locale(user_id: int) -> str:
            """Запрашивает текущую локаль пользователя без кеша."""
            _check_user(user_id)
            try:
                value = await pool.fetchval(
                    "select locale from public.users where user_id = $1",
                    user_id, timeout=3,
                )
            except (OSError, TimeoutError, asyncpg.PostgresError):
                raise RuntimeError("Временно не удалось прочитать язык.") from None
            return _locale(value)

        yield read_locale
    finally:
        await pool.close()


def _local_path(url: str) -> Path:
    """Разрешает лишь существующий файл SQLite в local_testing/data."""
    prefix = "sqlite+aiosqlite:///"
    if not url.startswith(prefix):
        raise ValueError("Для тестового языка нужен файловый SQLite URL.")
    raw = url[len(prefix):]
    candidate = Path(raw)
    if (
        not raw or any(c in raw for c in ("?", "#", "%", "\0"))
        or raw.replace("\\", "/").startswith("//")
        or (candidate.drive and not candidate.is_absolute())
        or ":" in raw.removeprefix(candidate.drive)
        or ".." in candidate.parts
    ):
        raise ValueError("Некорректный путь тестовой БД.")
    data = ROOT / "local_testing" / "data"
    path = (ROOT / raw).resolve()
    if data.resolve() != data or data not in path.parents or not path.is_file():
        raise ValueError("Нужен существующий файл в local_testing/data.")
    return path


def make_local_locale_reader() -> LocaleReader:
    """Выбирает тот же изолированный файл, что и полный тестовый Copilot."""
    from .demo_identity import _test_settings

    settings = _test_settings()
    path = _local_path(settings.get("TEST_DATABASE_URL") or "")
    uri = path.as_uri() + "?mode=ro"

    def read_sqlite(user_id: int) -> str:
        """Открывает файл только на чтение и не сохраняет соединение."""
        with closing(sqlite3.connect(uri, uri=True, timeout=2)) as conn:
            row = conn.execute(
                "select locale from main.users where user_id = ?", (user_id,)
            ).fetchone()
        return _locale(row[0] if row else None)

    async def read_locale(user_id: int) -> str:
        """Не блокирует цикл API и не скрывает временную ошибку чтения."""
        _check_user(user_id)
        try:
            return await asyncio.to_thread(read_sqlite, user_id)
        except sqlite3.Error:
            raise RuntimeError("Временно не удалось прочитать тестовый язык.") from None

    return read_locale
