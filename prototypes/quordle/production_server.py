"""Рабочий HTTP-сервер КВОРДЛИ без polling, автосоздания БД и демоданных."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
from collections.abc import AsyncIterator, Mapping
from contextlib import AsyncExitStack, suppress
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from urllib.parse import parse_qsl, urlsplit

import asyncpg
from aiohttp import web

from prototypes.wordli.definitions import StaticDefinitionCatalog
from prototypes.wordli.telegram_auth import MAX_TELEGRAM_USER_ID

from .engine import BOARD_COUNT, MAX_ATTEMPTS, QuordleEngine
from .reminder_locale import production_locale_reader
from .server import create_app, initialise_connection, notify_players
from .storage import Storage, _game_period
from .telegram_client import TelegramClient

DATABASE = "copilot_quordle"
COLUMNS = {
    "user_id": "bigint", "display_name": "text", "locale": "text",
    "game_data": "jsonb", "revision": "bigint", "rating": "integer",
    "played": "integer", "reminders_enabled": "boolean",
    "timezone_name": "text", "reminded_on": "date",
}
LOGGER = logging.getLogger(__name__)
RATING_BATCH = 32


@dataclass(frozen=True, slots=True)
class ProductionConfig:
    """Хранит явно заданные настройки рабочего приложения."""

    origin: str
    webapp_url: str
    database_url: str = field(repr=False)
    token: str = field(repr=False)
    expected_id: int
    expected_username: str
    reminders_enabled: bool
    port: int
    locale_database: str


def _origin(raw: str) -> str:
    """Принимает только постоянный HTTPS-origin без пути и реквизитов."""
    u = urlsplit(raw)
    host = u.hostname or ""
    if (
        u.scheme != "https" or u.path not in {"", "/"} or u.query or u.fragment
        or u.username is not None or u.password is not None
        or u.port not in {None, 443} or not host or "." not in host
        or host == "trycloudflare.com" or host.endswith(".trycloudflare.com")
        or not re.fullmatch(r"[a-z0-9.-]+", host)
        or any(not part or part.startswith("-") or part.endswith("-")
               for part in host.split("."))
        or not re.search(r"[a-z]", host.split(".")[-1])
        or raw.strip() != raw
    ):
        raise ValueError("КВОРДЛИ требует постоянный публичный HTTPS-origin.")
    return f"https://{host}"


def _database_url(dsn: str) -> str:
    """Проверяет выделенную рабочую БД и запрет параметров подмены DSN."""
    try:
        u = urlsplit(dsn)
        query = (
            parse_qsl(u.query, keep_blank_values=True, strict_parsing=True)
            if u.query else []
        )
        valid = (
            u.scheme in {"postgres", "postgresql"} and bool(u.hostname)
            and bool(u.username) and bool(u.password)
            and u.username not in {"postgres", "quordle_test"}
            and u.path == f"/{DATABASE}" and not u.fragment
            and (u.port is None or 0 < u.port <= 65535)
            and (not query or (
                len(query) == 1 and query[0][0] == "sslmode"
                and query[0][1] in {
                    "disable", "allow", "prefer", "require",
                    "verify-ca", "verify-full",
                }
            ))
        )
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("Нужен DSN отдельной рабочей БД КВОРДЛИ.")
    return dsn


def load_config(environ: Mapping[str, str] | None = None) -> ProductionConfig:
    """Читает окружение контейнера, не загружая файлы или тестовые значения."""
    env = os.environ if environ is None else environ
    if env.get("APP_ENV") != "production":
        raise ValueError("Нужен APP_ENV=production.")
    origin = _origin(env.get("QUORDLE_PUBLIC_ORIGIN", ""))
    link = env.get("QUORDLE_WEBAPP_URL", origin + "/quordle/")
    if not link.startswith(origin + "/") or not re.fullmatch(
        r"(?:/[a-zA-Z0-9_-]+)+/?", link[len(origin):]
    ):
        raise ValueError("URL игры должен вести в подкаталог её origin.")
    token = env.get("BOT_TOKEN", "")
    identifier = env.get("QUORDLE_EXPECTED_BOT_ID", "")
    username = env.get("QUORDLE_EXPECTED_BOT_USERNAME", "").removeprefix("@")
    if (
        not re.fullmatch(r"[1-9][0-9]{0,15}", identifier)
        or int(identifier) > MAX_TELEGRAM_USER_ID
        or not re.fullmatch(re.escape(identifier) + r":[A-Za-z0-9_-]+", token)
        or not re.fullmatch(r"[A-Za-z0-9_]{3,32}", username)
        or username.lower() == "tg_template_test_bot"
    ):
        raise ValueError("Не подтверждены реквизиты основного Telegram-бота.")
    reminders = env.get("QUORDLE_REMINDERS_ENABLED", "false").lower()
    port = env.get("QUORDLE_PORT", "8795")
    if reminders not in {"true", "false"}:
        raise ValueError("QUORDLE_REMINDERS_ENABLED требует true или false.")
    if not re.fullmatch(r"[1-9][0-9]{0,4}", port) or int(port) > 65535:
        raise ValueError("Неверный порт рабочего HTTP-сервера.")
    return ProductionConfig(
        origin=origin, webapp_url=link.rstrip("/") + "/",
        database_url=_database_url(env.get("QUORDLE_DATABASE_URL", "")),
        token=token, expected_id=int(identifier), expected_username=username,
        reminders_enabled=reminders == "true", port=int(port),
        locale_database=env.get("QUORDLE_LOCALE_DATABASE", ""),
    )


async def check_database(pool: asyncpg.Pool) -> None:
    """Только читает каталоги PostgreSQL и проверяет рабочие права и схему."""
    async with pool.acquire() as conn:
        if await conn.fetchval("select current_database()") != DATABASE:
            raise RuntimeError("Подключена другая БД вместо copilot_quordle.")
        if not await conn.fetchval(
            """
            select not (rolsuper or rolcreatedb or rolcreaterole or rolreplication
                or rolbypassrls or has_database_privilege(current_database(), 'CREATE')
                or has_schema_privilege('public', 'CREATE'))
            from pg_catalog.pg_roles where rolname = current_user
            """
        ):
            raise RuntimeError("Игровая роль имеет избыточные права.")
        rows = await conn.fetch(
            """
            select column_name, data_type from information_schema.columns
            where table_schema = 'public' and table_name = 'quordle_players'
            """
        )
        if {r["column_name"]: r["data_type"] for r in rows} != COLUMNS:
            raise RuntimeError("Схема КВОРДЛИ не совпадает с миграцией.")
        if not await conn.fetchval(
            """
            select has_table_privilege('public.quordle_players', 'SELECT')
                and has_table_privilege('public.quordle_players', 'INSERT')
                and has_table_privilege('public.quordle_players', 'UPDATE')
                and not has_table_privilege('public.quordle_players', 'DELETE')
                and not has_table_privilege('public.quordle_players', 'TRUNCATE')
                and exists (
                    select 1 from pg_catalog.pg_constraint
                    where conrelid = 'public.quordle_players'::regclass
                        and contype = 'p'
                        and pg_get_constraintdef(oid) = 'PRIMARY KEY (user_id)'
                ) and exists (
                    select 1 from pg_catalog.pg_index
                    where indrelid = 'public.quordle_players'::regclass
                        and indexrelid = to_regclass('public.quordle_rating_idx')
                        and indisvalid and indisready
                )
            """
        ):
            raise RuntimeError("Не подтверждены права или индексы КВОРДЛИ.")


async def verify_bot(bot: TelegramClient, config: ProductionConfig) -> None:
    """Сверяет настоящий ID и username бота до открытия HTTP-порта."""
    identity = await bot.get_me()
    if (
        not identity.is_bot or identity.id != config.expected_id
        or (identity.username or "").casefold() != config.expected_username.casefold()
    ):
        raise RuntimeError("Telegram вернул другую личность бота.")


def _validated_profile(row: asyncpg.Record) -> dict:
    """Не допускает обнуления рейтинга из повреждённой или пропавшей истории."""
    profile = row["game_data"]
    if not isinstance(profile, dict):
        raise ValueError("Некорректный снимок профиля.")
    history = profile.get("history", [])
    if not isinstance(history, list) or (
        not history and (row["played"] != 0 or row["rating"] is not None)
    ):
        raise ValueError("История не соответствует сохранённому результату.")
    for record in history:
        if not isinstance(record, dict):
            raise ValueError("Некорректная запись партии.")
        day = record["day"]
        answers, guesses = record["answers"], record["guesses"]
        if (
            not isinstance(day, str) or date.fromisoformat(day).isoformat() != day
            or not isinstance(answers, list) or len(answers) != BOARD_COUNT
            or not isinstance(guesses, list) or len(guesses) > MAX_ATTEMPTS
            or not all(isinstance(word, str) and len(word) == 5
                       for word in (*answers, *guesses))
            or len(set(answers)) != BOARD_COUNT
        ):
            raise ValueError("Некорректные исходные данные партии.")
    return profile


async def _rating_pass(
    connection: asyncpg.Connection, engine: QuordleEngine, now: datetime,
    *, apply: bool,
) -> tuple[int, int]:
    """Сверяет все профили порциями и при необходимости обновляет только кеш."""
    profiles = mismatches = 0
    cursor = None
    while True:
        rows = await connection.fetch(
            """
            -- для каждого профиля используем местный игровой день
            select
                user_id,
                game_data,
                timezone_name,
                rating,
                played
            from public.quordle_players
            where $1::bigint is null or user_id > $1
            order by user_id limit $2
            """,
            cursor, RATING_BATCH,
        )
        if not rows:
            return profiles, mismatches
        profiles += len(rows)
        cursor = rows[-1]["user_id"]
        changes = []
        for row in rows:
            profile = _validated_profile(row)
            day, _ = _game_period(now, row["timezone_name"], profile)
            stats = engine.stats(profile, day)
            if (row["rating"], row["played"]) != (stats["score"], stats["played"]):
                changes.append((row["user_id"], stats["score"], stats["played"]))
        mismatches += len(changes)
        if apply and changes:
            result = await connection.execute(
                """
                update public.quordle_players as p
                set rating = c.rating, played = c.played
                from unnest($1::bigint[], $2::integer[], $3::integer[])
                    as c(user_id, rating, played)
                where p.user_id = c.user_id
                """,
                *zip(*changes),
            )
            if result != f"UPDATE {len(changes)}":
                raise RuntimeError("Обновлены не все выбранные результаты.")


async def reconcile_ratings(
    pool: asyncpg.Pool, engine: QuordleEngine, *, apply: bool,
) -> dict[str, int]:
    """Атомарно сверяет рейтинг выделенной рабочей БД без обращения к Telegram."""
    await check_database(pool)
    now = datetime.now(timezone.utc)
    async with pool.acquire() as conn, conn.transaction(
        isolation="repeatable_read", readonly=not apply
    ):
        if apply:
            # Не допускаем новые ходы между чтением истории и проверкой записи.
            await conn.execute("set local lock_timeout = '5s'")
            await conn.execute(
                "lock table public.quordle_players in share row exclusive mode"
            )
        count, different = await _rating_pass(conn, engine, now, apply=apply)
        if apply and different:
            verified = await _rating_pass(conn, engine, now, apply=False)
            if verified != (count, 0):
                raise RuntimeError("Итоговая сверка рейтинга не прошла.")
    return {
        "profiles": count, "mismatches": different,
        "updated": different if apply else 0, "remaining": 0 if apply else different,
    }


async def _rating_command(config: ProductionConfig, *, apply: bool) -> None:
    """Печатает только агрегаты успешной сверки, без данных игроков."""
    async with asyncpg.create_pool(
        dsn=config.database_url, init=initialise_connection,
        server_settings={"search_path": "pg_catalog,public,pg_temp"},
        min_size=1, max_size=1, timeout=8, command_timeout=30,
    ) as pool:
        summary = await reconcile_ratings(pool, QuordleEngine(), apply=apply)
    print(json.dumps(summary))


async def create_production_app(config: ProductionConfig) -> web.Application:
    """Готовит API и управляет ресурсами на жизненном цикле aiohttp."""
    pool = asyncpg.create_pool(
        dsn=config.database_url, init=initialise_connection,
        server_settings={"search_path": "pg_catalog,public,pg_temp"},
        min_size=1, max_size=5, timeout=8, command_timeout=15,
    )
    storage = Storage(pool, QuordleEngine())
    app = create_app(
        storage, StaticDefinitionCatalog(), origin=config.origin,
        token=config.token, production=True,
    )

    async def resources(_: web.Application) -> AsyncIterator[None]:
        """Не допускает запуск с неподтверждённой БД либо Telegram-ботом."""
        async with pool, TelegramClient(config.token) as bot, AsyncExitStack() as stack:
            await check_database(pool)
            await verify_bot(bot, config)
            worker = None
            try:
                if config.reminders_enabled:
                    locale_reader = await stack.enter_async_context(
                        production_locale_reader(
                            config.database_url, config.locale_database
                        )
                    )
                    worker = asyncio.create_task(
                        notify_players(
                            storage, bot, config.webapp_url, locale_reader=locale_reader
                        )
                    )
                yield
            finally:
                if worker:
                    worker.cancel()
                    with suppress(asyncio.CancelledError):
                        await worker

    app.cleanup_ctx.append(resources)
    return app


def main(argv: list[str] | None = None) -> int:
    """Запускает API или явно выбранную разовую сверку без вывода реквизитов."""
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check-ratings", action="store_true",
                      help="только сверить сохранённый рейтинг с историей")
    mode.add_argument("--refresh-ratings", action="store_true",
                      help="пересчитать рейтинг и проверить до commit")
    args = parser.parse_args(argv)
    try:
        config = load_config()
        if args.check_ratings or args.refresh_ratings:
            asyncio.run(_rating_command(config, apply=args.refresh_ratings))
            return 0
        web.run_app(
            create_production_app(config), host="0.0.0.0", port=config.port,
            print=None, access_log=None,
        )
    except Exception as error:
        LOGGER.error("Операция КВОРДЛИ не выполнена: %s.", type(error).__name__)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
