"""Проверяет напоминания КВОРДЛИ без отправки сообщений людям."""

import asyncio
import os
import unittest
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import AsyncMock, Mock, call, patch
from zoneinfo import ZoneInfo

import asyncpg

from .engine import QuordleEngine
from .server import (
    LOCALE_RETRY_SECONDS,
    NOTICE,
    PG_FILE,
    initialise_connection,
    notify_due,
    notify_players,
)
from .storage import TEST_DATABASE, Player, ReminderClaim, Storage, _reminder_day
from .telegram_client import ReminderDelivery

NOW = datetime(2026, 11, 24, 6, 9, 30, tzinfo=timezone.utc)
ORIGIN = "https://games.example.org/"


class ReminderTest(unittest.IsolatedAsyncioTestCase):
    """Проверяет расписание и различает ответы Telegram без внешних служб."""

    def test_six_local_with_grace_and_dst(self) -> None:
        """Окно следует местным часам при переходе DST и смене суток."""
        for name, month in (
            ("Europe/Berlin", 1), ("Europe/Berlin", 7),
            ("Asia/Yerevan", 7), ("Pacific/Auckland", 1),
            ("Pacific/Kiritimati", 1), ("Pacific/Honolulu", 1),
        ):
            with self.subTest(zone=name, month=month):
                zone = ZoneInfo(name)
                start = datetime(2026, month, 4, 6, tzinfo=zone)
                for second in (-601, -1, 0, 1, 599, 600, 601):
                    instant = (
                        start + timedelta(seconds=second)
                    ).astimezone(timezone.utc)
                    expected = start.date() if 0 <= second <= 600 else None
                    self.assertEqual(_reminder_day(instant, name), expected)
        self.assertIsNone(_reminder_day(NOW, "Invalid/Missing"))
        with self.assertRaises(ValueError):
            _reminder_day(NOW.replace(tzinfo=None), "UTC")

    async def test_poll_interval_includes_processing(self) -> None:
        """Длительность обхода вычитается, а задержка никогда не отрицательна."""
        loop = Mock(time=Mock(side_effect=[0, 3, 15, 32, 32, 40]))
        notify = AsyncMock()
        sleep = AsyncMock(side_effect=[None, None, asyncio.CancelledError()])
        locale_reader = AsyncMock(return_value="ru")
        with (
            patch("prototypes.quordle.server.notify_due", new=notify),
            patch("asyncio.get_running_loop", return_value=loop),
            patch("asyncio.sleep", new=sleep),
            self.assertRaises(asyncio.CancelledError),
        ):
            await notify_players(
                AsyncMock(), AsyncMock(), ORIGIN, locale_reader=locale_reader
            )
        self.assertEqual(notify.await_count, 3)
        for args in notify.await_args_list:
            self.assertIs(args.kwargs["locale_reader"], locale_reader)
        self.assertEqual([call.args[0] for call in sleep.await_args_list], [12, 0, 7])

    async def test_delivery_outcomes(self) -> None:
        """Успех, явный отказ и потеря ответа не приравниваются к доставке."""
        for delivery in (
            ReminderDelivery("sent"),
            ReminderDelivery("retry", 90),
            ReminderDelivery("blocked"),
            ReminderDelivery("failed"),
        ):
            status = delivery.outcome
            with self.subTest(status=status):
                storage, bot = AsyncMock(), AsyncMock()
                claim = ReminderClaim(42, "ru", NOW.date(), "synthetic")
                locale_reader = AsyncMock(return_value="en")
                storage.reminder_candidates.return_value = [42]
                storage.claim_reminder.return_value = claim
                bot.send_message.return_value = delivery
                await notify_due(
                    storage, bot, ORIGIN, {42}, lambda: NOW,
                    locale_reader=locale_reader,
                )
                storage.claim_reminder.assert_awaited_once_with(42, NOW, {42})
                locale_reader.assert_awaited_once_with(42)
                args = (claim, status)
                if status == "retry":
                    args += (NOW + timedelta(seconds=90),)
                storage.finish_reminder.assert_awaited_once_with(*args)
                self.assertEqual(bot.send_message.await_args.args, (42, NOTICE["en"][0]))
        self.assertFalse(any("(" in text for text, _ in NOTICE.values()))

    async def test_localized_markup_opens_game_and_reuses_main_menu(self) -> None:
        """Во всех локалях первая кнопка открывает игру, вторая — главное меню."""
        back_labels = {
            "ru": "Назад на главную ↩️", "en": "Back to main ↩️",
            "es": "Volver al inicio ↩️", "uk": "Назад на головну ↩️",
        }
        self.assertEqual(NOTICE.keys(), back_labels.keys())
        for locale in (*back_labels, "unknown", None):
            with self.subTest(locale=locale):
                storage, bot = AsyncMock(), AsyncMock()
                storage.reminder_candidates.return_value = [42]
                storage.claim_reminder.return_value = ReminderClaim(
                    42, "en", NOW.date(), "claim"
                )
                bot.send_message.return_value = ReminderDelivery("sent")
                await notify_due(
                    storage, bot, ORIGIN, {42}, lambda: NOW,
                    locale_reader=AsyncMock(return_value=locale),
                )
                language = locale if locale in back_labels else "ru"
                text, _ = NOTICE[language]
                self.assertNotIn("\U0001f9e9", text)
                bot.send_message.assert_awaited_once_with(
                    42, text, reply_markup={"inline_keyboard": [
                        [{"text": "КВОРДЛИ", "web_app": {"url": ORIGIN}}],
                        [{"text": back_labels[language],
                          "callback_data": "wordli_back_to_main"}],
                    ]},
                )

    async def test_next_notice_uses_new_bot_language(self) -> None:
        """После смены языка не ждёт открытия игры и не использует старый язык."""
        storage, bot = AsyncMock(), AsyncMock()
        storage.reminder_candidates.return_value = [42]
        storage.claim_reminder.side_effect = [
            ReminderClaim(42, "uk", NOW.date(), "first"),
            ReminderClaim(42, "uk", NOW.date() + timedelta(days=1), "next"),
        ]
        bot.send_message.return_value = ReminderDelivery("sent")
        locale_reader = AsyncMock(side_effect=["en", "es"])
        for day in (NOW, NOW + timedelta(days=1)):
            await notify_due(
                storage, bot, ORIGIN, {42}, lambda: day,
                locale_reader=locale_reader,
            )
        self.assertEqual(locale_reader.await_args_list, [call(42), call(42)])
        self.assertEqual(
            [request.args for request in bot.send_message.await_args_list],
            [(42, NOTICE["en"][0]), (42, NOTICE["es"][0])],
        )

    async def test_locale_read_failure_retries_without_sending(self) -> None:
        """Сбой чтения ставит повтор и не мешает обработке другого игрока."""
        storage, bot = AsyncMock(), AsyncMock()
        failed = ReminderClaim(42, "en", NOW.date(), "first")
        ready = ReminderClaim(43, "en", NOW.date(), "second")
        storage.reminder_candidates.return_value = [42, 43]
        storage.claim_reminder.side_effect = [failed, ready]
        bot.send_message.return_value = ReminderDelivery("sent")
        private = "private-database-detail"
        locale_reader = AsyncMock(side_effect=[TimeoutError(private), "uk"])
        with self.assertLogs("prototypes.quordle.server", level="WARNING") as logs:
            await notify_due(
                storage, bot, ORIGIN, {42, 43}, lambda: NOW,
                locale_reader=locale_reader,
            )
        self.assertNotIn(private, "\n".join(logs.output))
        self.assertEqual(locale_reader.await_args_list, [call(42), call(43)])
        bot.send_message.assert_awaited_once()
        self.assertEqual(bot.send_message.await_args.args, (43, NOTICE["uk"][0]))
        self.assertEqual(
            storage.finish_reminder.await_args_list,
            [
                call(failed, "retry", NOW + timedelta(seconds=LOCALE_RETRY_SECONDS)),
                call(ready, "sent"),
            ],
        )

    async def test_cancel_does_not_claim_remaining_players(self) -> None:
        """При выключении неопределённым остаётся только начатый запрос."""
        storage, bot = AsyncMock(), AsyncMock()
        storage.reminder_candidates.return_value = [42, 43]
        storage.claim_reminder.return_value = ReminderClaim(42, "ru", NOW.date(), "claim")
        bot.send_message.side_effect = asyncio.CancelledError()
        locale_reader = AsyncMock(return_value="ru")
        with self.assertRaises(asyncio.CancelledError):
            await notify_due(
                storage, bot, ORIGIN, {42, 43}, lambda: NOW,
                locale_reader=locale_reader,
            )
        storage.claim_reminder.assert_awaited_once_with(42, NOW, {42, 43})
        locale_reader.assert_awaited_once_with(42)
        storage.finish_reminder.assert_not_awaited()


@unittest.skipUnless(os.getenv("QUORDLE_RUN_DB_TESTS") == "1", "Требуется тестовая БД")
class DatabaseReminderTest(unittest.IsolatedAsyncioTestCase):
    """Проверяет настоящие запросы только во временной таблице тестовой базы."""

    async def asyncSetUp(self) -> None:
        """Открывает один сеанс со своей временной копией структуры таблицы."""
        from dotenv import dotenv_values

        pg = dotenv_values(PG_FILE, interpolate=False)
        self.conn = await asyncpg.connect(
            host="127.0.0.1", port=55492, database=TEST_DATABASE, user="quordle_test",
            password=pg["POSTGRES_PASSWORD"], timeout=4,
        )
        self.addAsyncCleanup(self.conn.close)
        self.assertEqual(await self.conn.fetchval("select current_database()"), TEST_DATABASE)
        await initialise_connection(self.conn)
        await self.conn.execute(
            "create temporary table quordle_players "
            "(like public.quordle_players including all)"
        )
        await self.conn.execute("set search_path = pg_temp, pg_catalog")
        self.assertTrue(await self.conn.fetchval(
            "select relpersistence = 't' from pg_class "
            "where oid = 'quordle_players'::regclass"
        ))

        @asynccontextmanager
        async def acquire():
            """Предоставляет только изолированный сеанс теста."""
            yield self.conn

        pool = AsyncMock(acquire=acquire, execute=self.conn.execute, fetch=self.conn.fetch)
        self.clock = NOW
        self.storage = Storage(pool, QuordleEngine(), clock=lambda: self.clock)
        self.user = Player(42, "Тест")
        await self.conn.execute(
            """
            insert into quordle_players (user_id, display_name, timezone_name, reminders_enabled)
            values (42, 'Тест', 'UTC', true), (43, 'Нет допуска', 'UTC', true),
                (44, 'Нет согласия', 'UTC', false)
            """
        )

    async def test_claim_retry_and_delivery(self) -> None:
        """Поздний ответ, новый запуск и выключение не создают повторов."""
        storage = self.storage
        allowed = {42, 44}
        self.assertEqual(await storage.reminder_candidates(NOW, allowed), [42])
        self.assertEqual(await storage.reminder_candidates(NOW, set()), [])
        for uid in (43, 44):
            self.assertIsNone(await storage.claim_reminder(uid, NOW, allowed))
        first = await storage.claim_reminder(42, NOW, allowed)
        self.assertIsNotNone(first)
        self.assertIsNone(await storage.claim_reminder(42, NOW, allowed))
        mark = "select reminded_on from quordle_players where user_id = 42"
        self.assertIsNone(await self.conn.fetchval(mark))
        # К моменту отправки первое открытие уже не тратит новую четвёрку.
        state = await storage.operate(self.user, "state", {})
        self.assertNotIn("reminder", state)
        self.assertEqual(state["game"]["id"], f"{NOW.date()}:0")
        self.assertEqual(state["revision"], 1)
        self.assertIsNone(await storage.claim_reminder(42, NOW, allowed))
        later = NOW + timedelta(seconds=10)
        await storage.finish_reminder(first, "retry", later)
        self.assertIsNone(await storage.claim_reminder(42, NOW, allowed))
        second = await storage.claim_reminder(42, later, allowed)
        self.assertIsNotNone(second)
        await storage.finish_reminder(first, "sent")
        self.assertIsNone(await self.conn.fetchval(mark))
        await storage.finish_reminder(second, "sent")
        self.assertEqual(await self.conn.fetchval(mark), NOW.date())
        self.assertIsNone(await storage.claim_reminder(42, later, allowed))

    async def test_no_repeat_after_failure_or_outside_window(self) -> None:
        """Сетевой сбой не повторяется, запрос 429 ограничен тремя попытками."""
        for i in range(3):
            claim = await self.storage.claim_reminder(42, NOW, None)
            self.assertIsNotNone(claim, i)
            await self.storage.finish_reminder(claim, "retry", NOW)
        self.assertIsNone(await self.storage.claim_reminder(42, NOW, None))
        tomorrow = NOW + timedelta(days=1)
        self.assertIsNone(await self.storage.claim_reminder(42, tomorrow + timedelta(hours=1), None))
        claim = await self.storage.claim_reminder(42, tomorrow, None)
        await self.storage.finish_reminder(claim, "failed")
        self.assertIsNone(await self.storage.claim_reminder(42, tomorrow, None))
        next_day = tomorrow + timedelta(days=1)
        claim = await self.storage.claim_reminder(42, next_day, None)
        await self.storage.finish_reminder(claim, "blocked")
        self.assertFalse(await self.conn.fetchval(
            "select reminders_enabled from quordle_players where user_id = 42"
        ))
        self.assertIsNone(await self.conn.fetchval(
            "select reminded_on from quordle_players where user_id = 42"
        ))

    async def test_consent_and_local_game_rechecked_before_send(self) -> None:
        """Учитывает отзыв согласия и партию именно за местную дату."""
        await self.conn.execute(
            "update quordle_players set timezone_name = 'Pacific/Auckland' where user_id = 42"
        )
        local = NOW.replace(tzinfo=ZoneInfo("Pacific/Auckland"))
        utc = local.astimezone(timezone.utc)
        self.assertNotEqual(utc.date(), local.date())
        self.assertEqual(await self.storage.reminder_candidates(utc, {42}), [42])
        await self.conn.execute(
            "update quordle_players set reminders_enabled = false where user_id = 42"
        )
        self.assertIsNone(await self.storage.claim_reminder(42, utc, {42}))
        profile = {}
        yesterday = local.date() - timedelta(days=1)
        for day in (yesterday, local.date()):
            self.storage.engine.bootstrap(profile, day)
            for answer in profile["history"][-1]["answers"]:
                state = self.storage.engine.submit(profile, answer, day)
            self.assertEqual(state["game"]["status"], "won")
        await self.conn.execute(
            "update quordle_players set game_data = $1::jsonb, reminders_enabled = true "
            "where user_id = 42",
            profile,
        )
        self.assertIsNone(await self.storage.claim_reminder(42, utc, {42}))

    async def test_saves_new_game_before_send_without_waiting_for_open(self) -> None:
        """В первую секунду окна отправщик видит закоммиченную четвёрку."""
        local = datetime(2026, 11, 24, 6, tzinfo=ZoneInfo("Pacific/Auckland"))
        start = local.astimezone(timezone.utc)
        yesterday = local.date() - timedelta(days=1)
        profile: dict[str, Any] = {}
        self.storage.engine.bootstrap(profile, yesterday)
        answer = profile["history"][0]["answers"][0]
        self.storage.engine.submit(profile, answer, yesterday)
        old_game = dict(profile["history"][0])
        await self.conn.execute(
            "update quordle_players "
            "set timezone_name = 'Pacific/Auckland', game_data = $1, revision = 12 "
            "where user_id = $2",
            profile, self.user.user_id,
        )
        bot = AsyncMock()

        async def send(user_id: int, *args: Any, **kwargs: Any) -> ReminderDelivery:
            """Не открывает игру: проверяет запись до вызова её API."""
            self.assertFalse(self.conn.is_in_transaction())
            row = await self.conn.fetchrow(
                "select game_data, revision from quordle_players where user_id = $1",
                user_id,
            )
            old, new = row["game_data"]["history"]
            self.assertEqual(old, old_game)
            self.assertEqual((new["day"], new["index"], new["guesses"]), (
                local.date().isoformat(), 0, [],
            ))
            self.assertEqual(len(set(new["answers"])), 4)
            self.assertEqual(row["revision"], 13)
            return ReminderDelivery("sent")

        bot.send_message.side_effect = send
        locale = AsyncMock(return_value="ru")
        before = start - timedelta(seconds=1)
        await notify_due(
            self.storage, bot, ORIGIN, {self.user.user_id}, lambda: before,
            locale_reader=locale,
        )
        bot.send_message.assert_not_awaited()
        await notify_due(
            self.storage, bot, ORIGIN, {self.user.user_id}, lambda: start,
            locale_reader=locale,
        )
        bot.send_message.assert_awaited_once()
        self.clock = start
        state = await self.storage.operate(self.user, "state", {})
        self.assertEqual(state["game"]["id"], f"{local.date()}:0")
        self.assertEqual(state["revision"], 13)
