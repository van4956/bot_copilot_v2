"""Проверяет рабочую конфигурацию КВОРДЛИ без PostgreSQL и Telegram."""

import asyncio
import copy
import unittest
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from . import production_server as prod
from .server import create_app
from .test_integration import signed_data


def environment() -> dict[str, str]:
    """Возвращает вымышленные реквизиты, не обращаясь к окружению."""
    return {
        "APP_ENV": "production",
        "QUORDLE_PUBLIC_ORIGIN": "https://games.example.org",
        "QUORDLE_DATABASE_URL": (
            "postgresql://quordle_runtime:fake_password@postgres:5432/copilot_quordle"
        ),
        "QUORDLE_EXPECTED_BOT_ID": "1234",
        "QUORDLE_EXPECTED_BOT_USERNAME": "@sample_game_bot",
        "QUORDLE_LOCALE_DATABASE": "copilot_main",
        "BOT_TOKEN": "1234:dummy_token",
    }


class ConfigTest(unittest.TestCase):
    """Проверяет защитные ограничения рабочего контура."""

    def test_dedicated_runtime(self) -> None:
        """Без параметров рассылка выключена, ссылка ведёт в подкаталог."""
        env = environment()
        config = prod.load_config(env)
        self.assertFalse(config.reminders_enabled)
        self.assertEqual(config.port, 8795)
        self.assertEqual(config.webapp_url, config.origin + "/quordle/")
        self.assertNotIn("dummy_token", repr(config))
        self.assertNotIn("fake_password", repr(config))
        enabled = prod.load_config(env | {
            "QUORDLE_REMINDERS_ENABLED": "true",
            "QUORDLE_WEBAPP_URL": config.origin + "/games/quordle/",
        })
        self.assertTrue(enabled.reminders_enabled)
        self.assertEqual(enabled.webapp_url, config.origin + "/games/quordle/")

    def test_invalid_runtime(self) -> None:
        """Не разрешает тестовую БД, подмену бота и сторонний URL."""
        env = environment()
        dsn = env["QUORDLE_DATABASE_URL"]
        for key, value in (
            ("APP_ENV", "test"),
            ("QUORDLE_PUBLIC_ORIGIN", "https://foo.trycloudflare.com"),
            ("QUORDLE_PUBLIC_ORIGIN", "http://games.example.org"),
            ("QUORDLE_PUBLIC_ORIGIN", "https://games.example.org/quordle/"),
            ("QUORDLE_WEBAPP_URL", "https://evil.example.org/quordle/"),
            ("QUORDLE_WEBAPP_URL", "https://games.example.org/../wordli"),
            ("QUORDLE_DATABASE_URL", dsn + "_test"),
            ("QUORDLE_DATABASE_URL", dsn + "?dbname=copilot"),
            ("QUORDLE_DATABASE_URL", dsn.replace("quordle_runtime", "postgres")),
            ("QUORDLE_EXPECTED_BOT_ID", "1235"),
            ("QUORDLE_EXPECTED_BOT_USERNAME", "@TG_Template_Test_Bot"),
            ("QUORDLE_EXPECTED_BOT_USERNAME", ""),
            ("BOT_TOKEN", ""),
            ("QUORDLE_REMINDERS_ENABLED", "yes"),
            ("QUORDLE_PORT", "0"),
        ):
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                prod.load_config(env | {key: value})

    def test_production_excludes_preview_and_allowlist(self) -> None:
        """Рабочий API не принимает локальный просмотр или тестовый список."""
        for extra in ({"preview": True}, {"allowed": set()}, {"token": ""}):
            kwargs = {"token": "test-token", "production": True} | extra
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                create_app(AsyncMock(), MagicMock(), origin="https://example.org", **kwargs)


class RuntimeTest(unittest.IsolatedAsyncioTestCase):
    """Проверяет API, допуск и жизненный цикл с искусственными ресурсами."""

    async def test_get_me_identity(self) -> None:
        """Сверяет тип аккаунта, ID и фактическое имя настоящего бота."""
        config = prod.load_config(environment())
        bot = AsyncMock()
        for identifier, username, is_bot, valid in (
            (1234, "SAMPLE_GAME_BOT", True, True),
            (1234, "tg_template_test_bot", True, False),
            (1234, None, True, False),
            (1234, "sample_game_bot", False, False),
            (1235, "sample_game_bot", True, False),
        ):
            with self.subTest(username=username, identifier=identifier, is_bot=is_bot):
                bot.get_me.return_value = SimpleNamespace(
                    id=identifier, username=username, is_bot=is_bot,
                )
                if valid:
                    await prod.verify_bot(bot, config)
                else:
                    with self.assertRaises(RuntimeError):
                        await prod.verify_bot(bot, config)
                bot.get_me.assert_awaited_with()

    async def test_schema_without_ddl(self) -> None:
        """Каталоги только читаются, несовпадения блокируют запуск."""
        pool = MagicMock()
        conn = AsyncMock()
        pool.acquire.return_value.__aenter__.return_value = conn
        columns = [{"column_name": k, "data_type": v} for k, v in prod.COLUMNS.items()]
        for db, rights, schema, checks, valid in (
            (prod.DATABASE, True, columns, True, True),
            ("copilot_quordle_test", True, columns, True, False),
            (prod.DATABASE, False, columns, True, False),
            (prod.DATABASE, True, columns[:-1], True, False),
            (prod.DATABASE, True, columns, False, False),
        ):
            with self.subTest(db=db, rights=rights, checks=checks, count=len(schema)):
                conn.fetchval.side_effect = [db, rights, checks]
                conn.fetch.return_value = schema
                if valid:
                    await prod.check_database(pool)
                else:
                    with self.assertRaises(RuntimeError):
                        await prod.check_database(pool)
        conn.execute.assert_not_awaited()
        queries = conn.fetchval.await_args_list + conn.fetch.await_args_list
        self.assertTrue(all(call.args[0].lstrip().startswith("select ") for call in queries))

    async def test_signed_public_api_and_db_health(self) -> None:
        """В рабочей игре нужен подлинный initData, но не список тестеров."""
        config = prod.load_config(environment())
        storage = AsyncMock()
        storage.operate.return_value = {"revision": 1}
        app = create_app(
            storage, MagicMock(), origin=config.origin,
            token=config.token, production=True,
        )
        headers = {"Host": "games.example.org", "Origin": config.origin}
        async with TestClient(TestServer(app)) as client:
            response = await client.post("/api/state", json={}, headers=headers)
            self.assertEqual(response.status, 401)
            self.assertNotIn("тестов", (await response.json())["message"])
            for uid in (10, 99):
                signed = headers | {"X-Telegram-Init-Data": signed_data(uid, config.token)}
                response = await client.post("/api/state", json={}, headers=signed)
                self.assertEqual(response.status, 200)
                self.assertEqual(storage.operate.await_args.args[0].user_id, uid)
            response = await client.post(
                "/api/state", json={}, headers=signed | {"Origin": "https://other.org"}
            )
            self.assertEqual(response.status, 403)
            self.assertEqual((await client.get("/health")).status, 200)
            storage.pool.fetchval.assert_awaited_once_with(
                "select 1 from public.quordle_players limit 0", timeout=3
            )
            storage.pool.fetchval.side_effect = TimeoutError()
            self.assertEqual((await client.get("/health")).status, 503)

    async def test_startup_and_optional_worker(self) -> None:
        """Проверки обязательны, а отправитель запускается только явно."""
        config = prod.load_config(environment())
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                pool = MagicMock()
                bot_class = MagicMock()
                reader_context = MagicMock()
                reader = reader_context.return_value.__aenter__.return_value
                expected_bot = bot_class.return_value.__aenter__.return_value
                with (
                    patch.object(prod.asyncpg, "create_pool", return_value=pool),
                    patch.object(prod, "TelegramClient", bot_class),
                    patch.object(prod, "check_database", new_callable=AsyncMock) as db,
                    patch.object(prod, "verify_bot", new_callable=AsyncMock) as verify,
                    patch.object(prod, "production_locale_reader", reader_context),
                    patch.object(prod, "notify_players", new_callable=AsyncMock) as worker,
                ):
                    current = replace(config, reminders_enabled=enabled)
                    app = await prod.create_production_app(current)
                    runner = web.AppRunner(app)
                    await runner.setup()
                    try:
                        db.assert_awaited_once_with(pool)
                        verify.assert_awaited_once_with(expected_bot, current)
                        await asyncio.sleep(0)
                        if enabled:
                            self.assertEqual(worker.await_args.args[2], config.webapp_url)
                            reader_context.assert_called_once_with(
                                config.database_url, "copilot_main"
                            )
                            self.assertIs(worker.await_args.kwargs["locale_reader"], reader)
                        else:
                            worker.assert_not_called()
                            reader_context.assert_not_called()
                    finally:
                        await runner.cleanup()
                    pool.__aexit__.assert_awaited_once()
                    bot_class.return_value.__aexit__.assert_awaited_once()
                    if enabled:
                        reader_context.return_value.__aexit__.assert_awaited_once()

    async def test_rating_command_does_not_open_locale_database(self) -> None:
        """Разовая сверка рейтинга не требует настроенного источника языка."""
        env = environment()
        env.pop("QUORDLE_LOCALE_DATABASE")
        config = prod.load_config(env | {"QUORDLE_REMINDERS_ENABLED": "true"})
        with (
            patch.object(prod.asyncpg, "create_pool", return_value=MagicMock()) as pool,
            patch.object(prod, "reconcile_ratings", new=AsyncMock(return_value={})),
            patch.object(prod, "production_locale_reader") as locales,
            patch("builtins.print"),
        ):
            await prod._rating_command(config, apply=False)
        self.assertEqual(pool.call_count, 1)
        self.assertEqual(pool.call_args.kwargs["dsn"], config.database_url)
        locales.assert_not_called()


class RatingCommandTest(unittest.IsolatedAsyncioTestCase):
    """Проверяет миграцию рейтинга на синтетических историях без PostgreSQL."""

    def setUp(self) -> None:
        """Подменяет таблицу с транзакционным откатом и порционным обходом."""
        clock = patch.object(prod, "datetime")
        clock.start().now.return_value = datetime(
            2026, 2, 10, 12, tzinfo=timezone.utc,
        )
        self.addCleanup(clock.stop)
        answers = ["ПАРУС", "КОШКА", "ГРУША", "ЛИМОН"]
        history = [
            {"day": f"2026-01-0{day}", "answers": answers, "guesses": answers}
            for day in range(1, 7)
        ]
        self.rows = {
            i: {
                "user_id": i, "game_data": {"history": history},
                "rating": 10000, "played": 6, "revision": 7,
                "reminders_enabled": True, "timezone_name": "Europe/Moscow",
            } for i in (1, 2, 3)
        }
        self.rows[1]["game_data"] = {}
        self.rows[1].update(rating=None, played=0)
        self.rows[3].update(rating=None, played=0)
        self.conn = MagicMock()
        self.conn.transaction.side_effect = self.transaction
        self.conn.fetch = AsyncMock(side_effect=self.fetch)
        self.conn.execute = AsyncMock(side_effect=self.execute)
        self.pool = MagicMock()
        self.pool.acquire.return_value.__aenter__.return_value = self.conn
        patcher = patch.object(prod, "check_database", new_callable=AsyncMock)
        self.check = patcher.start()
        self.addCleanup(patcher.stop)
        self.engine = prod.QuordleEngine()

    @asynccontextmanager
    async def transaction(
        self, *, isolation: str, readonly: bool
    ) -> AsyncIterator[None]:
        """Возвращает таблицу в исходное состояние при любой ошибке."""
        self.assertEqual(isolation, "repeatable_read")
        saved = copy.deepcopy(self.rows)
        self.readonly = readonly
        try:
            yield
        except BaseException:
            self.rows = saved
            raise

    async def fetch(self, sql: str, after: int | None, limit: int) -> list:
        """Воспроизводит только чтение одной страницы в порядке ключей."""
        self.assertIn("from public.quordle_players", sql)
        self.assertIn("order by user_id limit $2", sql)
        return [
            row for uid, row in sorted(self.rows.items())
            if after is None or uid > after
        ][:limit]

    async def execute(self, sql: str, *args: tuple) -> str:
        """Разрешает только блокировку и обновление двух производных полей."""
        self.assertFalse(self.readonly)
        if not args:
            self.assertIn(sql, {
                "set local lock_timeout = '5s'",
                "lock table public.quordle_players in share row exclusive mode",
            })
            return ""
        self.assertEqual(
            sql.split("set", 1)[1].split("from", 1)[0].strip(),
            "rating = c.rating, played = c.played",
        )
        for uid, rating, played in zip(*args):
            self.rows[uid].update(rating=rating, played=played)
        return f"UPDATE {len(args[0])}"

    async def test_apply_verify_and_repeat(self) -> None:
        """Находит старую шкалу и нулевой кеш, второй запуск ничего не пишет."""
        initial = copy.deepcopy(self.rows)
        with patch.object(prod, "RATING_BATCH", 1):
            check = await prod.reconcile_ratings(self.pool, self.engine, apply=False)
            self.assertEqual(check, dict(profiles=3, mismatches=2, updated=0, remaining=2))
            self.assertEqual(self.rows, initial)
            self.conn.execute.assert_not_awaited()
            applied = await prod.reconcile_ratings(self.pool, self.engine, apply=True)
            self.assertEqual(applied, dict(profiles=3, mismatches=2, updated=2, remaining=0))
            for uid in (2, 3):
                initial[uid].update(rating=250, played=6)
            self.assertEqual(self.rows, initial)
            again = await prod.reconcile_ratings(self.pool, self.engine, apply=True)
            self.assertEqual(again, dict(profiles=3, mismatches=0, updated=0, remaining=0))
        self.check.assert_awaited_with(self.pool)

    async def test_bad_profile_rolls_back_previous_batch(self) -> None:
        """Отсутствующая история с ненулевым кешем прерывает всю транзакцию."""
        self.rows[3].update(game_data={}, rating=999)
        initial = copy.deepcopy(self.rows)
        with patch.object(prod, "RATING_BATCH", 1), self.assertRaises(ValueError):
            await prod.reconcile_ratings(self.pool, self.engine, apply=True)
        self.assertEqual(self.rows, initial)

    async def test_failed_verification_rolls_back(self) -> None:
        """Недостоверный ответ хранилища не приводит к частичному пересчёту."""
        initial = copy.deepcopy(self.rows)
        self.conn.execute.side_effect = lambda sql, *args: (
            f"UPDATE {len(args[0])}" if args else ""
        )
        with self.assertRaisesRegex(RuntimeError, "сверка"):
            await prod.reconcile_ratings(self.pool, self.engine, apply=True)
        self.assertEqual(self.rows, initial)

    async def test_guard_precedes_profile_access(self) -> None:
        """Остановка охранной проверки запрещает даже чтение снимков."""
        self.check.side_effect = RuntimeError("wrong database")
        with self.assertRaises(RuntimeError):
            await prod.reconcile_ratings(self.pool, self.engine, apply=True)
        self.pool.acquire.assert_not_called()


if __name__ == "__main__":
    unittest.main()
