"""Проверки чтения локали без рабочих баз, профилей и сетевых запросов."""

import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from . import reminder_locale as locales

DSN = "postgresql://quordle_runtime:p%40ss@db:5432/copilot_quordle?sslmode=require"
MAIN_DB = "copilot_main"


class PostgresLocaleTest(unittest.IsolatedAsyncioTestCase):
    """Проверяет ограниченную роль, пул и отсутствие кеша на подменах."""

    def setUp(self) -> None:
        """Готовит пустой макет PostgreSQL без соединения."""
        self.pool = MagicMock()
        conn = self.pool.acquire.return_value.__aenter__.return_value
        self.check = conn.fetchval = AsyncMock(side_effect=[True, True])
        self.pool.close = AsyncMock()
        self.pool.fetchval = AsyncMock()
        self.factory = AsyncMock(return_value=self.pool)
        patcher = patch.object(locales.asyncpg, "create_pool", self.factory)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_dsn_changes_only_database(self) -> None:
        """Имя не может подменить адрес, роль, способ подключения или базу игр."""
        self.assertEqual(
            locales.locale_database_url(DSN, MAIN_DB),
            DSN.replace("/copilot_quordle?", "/copilot_main?"),
        )
        for name in (
            "", "/evil", "demo?role=test", "x:y", "x/abc", "postgres",
            "copilot_quordle", "copilot_quordle_test", "template1", "x" * 64,
        ):
            with self.subTest(name=name), self.assertRaises(ValueError):
                locales.locale_database_url(DSN, name)
        for dsn in (
            DSN.replace("quordle_runtime", "bot_app"),
            DSN.replace("/copilot_quordle?", "/other?"),
            DSN + "&host=other", DSN + "&user=postgres", DSN + "#fragment",
        ):
            with self.subTest(dsn=dsn), self.assertRaises(ValueError):
                locales.locale_database_url(dsn, MAIN_DB)

    async def test_reads_current_locale_and_propagates_outage(self) -> None:
        """Читает каждый раз; сбой запроса не превращает в русское сообщение."""
        self.pool.fetchval.side_effect = [
            "ES_mx", "uk-UA", "de", None, TimeoutError("secret_url")
        ]
        async with locales.production_locale_reader(DSN, MAIN_DB) as reader:
            for expected in ("es", "uk", "ru", "ru"):
                self.assertEqual(await reader(42), expected)
            with self.assertRaisesRegex(RuntimeError, "Временно") as error:
                await reader(42)
            self.assertNotIn("secret_url", str(error.exception))
            with self.assertRaises(ValueError):
                await reader(-1)
        self.pool.close.assert_awaited_once()
        self.assertEqual(self.pool.fetchval.await_count, 5)
        self.pool.fetchval.assert_awaited_with(
            "select locale from public.users where user_id = $1", 42, timeout=3
        )
        options = self.factory.await_args.kwargs
        self.assertEqual(options["min_size"], 1)
        self.assertEqual(options["max_size"], 1)
        self.assertEqual(options["server_settings"]["default_transaction_read_only"], "on")

    async def test_rejects_wrong_identity_or_column_rights(self) -> None:
        """При неверной базе или лишних правах не читается ни одна локаль."""
        for checks in ([False], [True, False]):
            with self.subTest(checks=checks):
                self.check.side_effect = checks
                with self.assertRaises(RuntimeError):
                    async with locales.production_locale_reader(DSN, MAIN_DB):
                        self.fail("Небезопасный источник принят")
        self.assertEqual(self.pool.close.await_count, 2)
        self.pool.fetchval.assert_not_awaited()


class LocalLocaleTest(unittest.IsolatedAsyncioTestCase):
    """Использует только временную синтетическую SQLite вне проекта."""

    def setUp(self) -> None:
        """Создаёт временный корень, не открывая локальные файлы игрока."""
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        patcher = patch.object(locales, "ROOT", self.root)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.data = self.root / "local_testing" / "data"
        self.data.mkdir(parents=True)
        self.url = "sqlite+aiosqlite:///local_testing/data/sample.sqlite3"

    async def test_reads_only_configured_file_without_cache(self) -> None:
        """Приоритет у тестового файла, а смена языка видна без перезапуска."""
        path = self.data / "sample.sqlite3"
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("create table users (user_id integer, locale text)")
            conn.execute("insert into users values (42, 'en')")
            conn.commit()
            with (
                patch("prototypes.quordle.demo_identity._test_settings",
                      return_value={"TEST_DATABASE_URL": self.url}),
                patch.dict(os.environ, TEST_DATABASE_URL="postgresql://wrong"),
            ):
                reader = locales.make_local_locale_reader()
            with patch.object(locales.sqlite3, "connect", wraps=sqlite3.connect) as connect:
                self.assertEqual(await reader(42), "en")
                self.assertEqual(await reader(51), "ru")
                self.assertEqual(connect.call_args.args, (path.as_uri() + "?mode=ro",))
                self.assertTrue(connect.call_args.kwargs["uri"])
            conn.execute("update users set locale = 'es-ES' where user_id = 42")
            conn.commit()
            self.assertEqual(await reader(42), "es")
        path.unlink()
        with self.assertRaises(RuntimeError):
            await reader(42)
        self.assertFalse(path.exists())

    def test_forbids_external_database_or_non_test_mode(self) -> None:
        """Не создаёт файл, не принимает чужой путь, URI-параметры или прод."""
        from .demo_identity import DemoError

        (self.root / "foreign.db").touch()
        (self.data / "sample.sqlite3").touch()
        for url in (
            "", "sqlite+aiosqlite:///:memory:", "postgresql://db/copilot",
            self.url + "?mode=rwc", self.url + "#x",
            self.url.replace("sample.sqlite3", "../foreign.db"),
            self.url.replace("local_testing/data/sample.sqlite3", "foreign.db"),
            self.url.replace("sample.sqlite3", "missing.db"),
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                locales._local_path(url)
        self.assertFalse((self.data / "missing.db").exists())
        with patch.dict(os.environ, APP_ENV="production"), self.assertRaises(DemoError):
            locales.make_local_locale_reader()
