"""Проверяет контракты API и атомарные ходы в выделенной тестовой БД."""

import asyncio
import hashlib
import hmac
import json
import os
import subprocess
import sys
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from textwrap import dedent
from unittest.mock import AsyncMock, MagicMock, Mock
from urllib.parse import urlencode
from uuid import uuid4

import asyncpg
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request

from .engine import GameError, QuordleEngine
from .server import PG_FILE, create_app, initialise_connection
from .storage import TEST_DATABASE, Player, RevisionConflict, Storage


class ApiDependenciesTest(unittest.TestCase):
    """Проверяет импорты в чистом интерпретаторе без polling-зависимостей."""

    def test_production_and_local_api_need_no_polling_framework(self) -> None:
        """Без aiogram рабочий модуль импортируется, тестовый доходит до пула."""
        script = dedent("""
            import asyncio
            import sys
            from types import SimpleNamespace
            from unittest.mock import patch

            sys.modules["aiogram"] = None
            sys.modules["dotenv"] = None
            from prototypes.quordle import production_server, server

            values = {
                "POSTGRES_DB": "copilot_quordle_test",
                "POSTGRES_USER": "quordle_test", "POSTGRES_PASSWORD": "0" * 64,
                "APP_ENV": "test", "BOT_TOKEN_TEST": "42:dummy",
                "EXPECTED_TEST_BOT_ID": "42", "OWNER": "10",
                "EXPECTED_TEST_BOT_USERNAME": "tg_template_test_bot",
            }
            sys.modules["dotenv"] = SimpleNamespace(
                dotenv_values=lambda *args, **kwargs: values
            )
            class OfflineStop(Exception):
                'Останавливает тест до первого подключения.'

            with patch.dict("os.environ", APP_ENV="test"), patch.object(
                server.asyncpg, "create_pool", side_effect=OfflineStop
            ) as pool:
                try:
                    asyncio.run(server.run("https://test.invalid", 8792, False))
                except OfflineStop:
                    pass
                pool.assert_called_once()
            assert "prototypes.quordle.demo_bot" not in sys.modules
        """)
        subprocess.run(
            [sys.executable, "-B", "-c", script],
            cwd=Path(__file__).resolve().parents[2], check=True,
            capture_output=True, timeout=30,
        )


def signed_data(user_id: int, token: str) -> str:
    """Создаёт подписанный Telegram-запрос с искусственным профилем."""
    values = {
        "user": json.dumps({"id": user_id, "first_name": "Тест"}),
        "auth_date": str(int(time.time())),
    }
    message = "\n".join(f"{k}={v}" for k, v in sorted(values.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    values["hash"] = hmac.new(secret, message.encode(), hashlib.sha256).hexdigest()
    return urlencode(values)


class ApiTest(unittest.IsolatedAsyncioTestCase):
    """Тестирует доступ без настоящего бота и данных пользователей."""

    async def test_authorisation_origin_and_word_rights(self) -> None:
        """Проверяет допуск игрока и доступ к определению текущего итога."""
        token = "fixture-token"
        storage = AsyncMock()
        storage.operate.return_value = {"revision": 1}
        storage.get_definition_permission.return_value = False
        catalog = Mock()
        catalog.lookup.return_value = {"definitions": ["Пояснение слова."]}
        app = create_app(
            storage, catalog, origin="https://quordle.test",
            token=token, allowed={123},
        )
        async with TestClient(TestServer(app)) as client:
            host = {"Host": "quordle.test"}
            response = await client.post("/api/state", json={}, headers=host)
            self.assertEqual(response.status, 401)
            foreign = host | {"X-Telegram-Init-Data": signed_data(321, token)}
            response = await client.post("/api/state", json={}, headers=foreign)
            self.assertEqual(response.status, 403)
            signed = host | {"X-Telegram-Init-Data": signed_data(123, token)}
            response = await client.post("/api/state", json={}, headers=signed)
            self.assertEqual(await response.json(), {"revision": 1})
            timezone_request = {"timezone": "Asia/Yerevan"}
            response = await client.post(
                "/api/state", json=timezone_request, headers=signed
            )
            self.assertEqual(response.status, 200)
            player, action, payload = storage.operate.await_args.args
            self.assertEqual((player.user_id, action, payload), (
                123, "state", timezone_request,
            ))
            spoofed = signed | {"Origin": "https://elsewhere.test"}
            response = await client.post("/api/state", json={}, headers=spoofed)
            self.assertEqual(response.status, 403)
            response = await client.post(
                "/api/definition", json={"word": "ПАРУС"}, headers=signed
            )
            self.assertEqual(response.status, 403)
            self.assertEqual((await response.json())["error"], "word_not_revealed")
            catalog.lookup.assert_not_called()
            storage.get_definition_permission.return_value = True
            response = await client.post(
                "/api/definition", json={"word": "парус"}, headers=signed
            )
            self.assertEqual(response.status, 200)
            card = await response.json()
            self.assertEqual(card["definition"], "Пояснение слова.")
            storage.get_definition_permission.assert_awaited_with(123, "ПАРУС")
            catalog.lookup.assert_called_once_with("ПАРУС")
            for path in ("/rating_card.js", "/rating_card.css"):
                response = await client.get(path)
                self.assertEqual(response.status, 200)
                self.assertIn("rating-trigger", await response.text())
            response = await client.get("/storage.py")
            self.assertEqual(response.status, 404)


class RatingRefreshTest(unittest.IsolatedAsyncioTestCase):
    """Проверяет пересчёт сохранённого тестового рейтинга."""

    @staticmethod
    def win(day: str) -> dict:
        """Собирает идеальную победу в указанный день."""
        answers = ["ПАРУС", "КОШКА", "ГРУША", "ЛИМОН"]
        return {"day": day, "answers": answers, "guesses": answers}

    async def test_rating_api_public_details(self) -> None:
        """Частичное решение даёт очки, но не победу и не попытки в среднем."""
        now = datetime(2026, 12, 11, 12, tzinfo=timezone.utc)
        history = [self.win("2026-11-01")]
        history.extend(self.win(f"2026-12-{day:02}") for day in range(7, 12))
        history[2]["guesses"] = ["АРГОН"] + history[2]["answers"]
        history[3]["guesses"] = ["ПАРУС", "КОШКА"] + ["АРГОН"] * 7
        history[4]["guesses"] = ["АРГОН"] * 3 + history[4]["answers"]
        history[5]["guesses"] = ["ПАРУС"]
        player = {
            "user_id": 123,
            "display_name": "Анна",
            "timezone_name": "UTC",
            "game_data": {"history": history},
        }
        pool = MagicMock()
        pool.fetch = AsyncMock(return_value=[player])
        storage = Storage(pool, QuordleEngine(), clock=lambda: now)
        token = "fixture-token"
        app = create_app(
            storage, Mock(), origin="https://quordle.test", token=token,
            allowed={123},
        )
        stream = Mock()
        stream.readany = AsyncMock(side_effect=[b"{}", b""])
        request = make_mocked_request(
            "POST",
            "/api/rating",
            headers={
                "Host": "quordle.test",
                "Content-Type": "application/json",
                "X-Telegram-Init-Data": signed_data(123, token),
            },
            match_info={"action": "rating"},
            payload=stream,
            app=app,
        )
        route = await app.router.resolve(request)
        response = await route.handler(request)
        self.assertEqual(response.status, 200)
        expected = {
            "name": "Анна",
            "rank": 1,
            "is_self": True,
            "played": 4,
            "score": 135,
            "details": {
                "wins": 3,
                "average": (4 + 5 + 7) / 3,
                "best_streak": 2,
                "points": 45 + 40 + 10 + 30,
                "bonus": 10,
            },
        }
        self.assertEqual(json.loads(response.text), {"rating": [expected]})

    async def test_refresh_only_changed_rating(self) -> None:
        """Убирает устаревший рейтинг, сохраняя число игр за всё время."""
        connection = MagicMock()
        connection.fetchval = AsyncMock(return_value=TEST_DATABASE)
        connection.executemany = AsyncMock()
        pool = MagicMock()
        pool.acquire.return_value.__aenter__.return_value = connection
        now = datetime(2026, 11, 10, 12, tzinfo=timezone.utc)
        wins = [self.win(f"2026-11-0{day}") for day in range(1, 6)]
        loss = {**wins[0], "guesses": ["ПАРУС"] + ["АРГОН"] * 8}
        connection.fetch = AsyncMock(return_value=[
            {"user_id": 1, "game_data": {"history": wins[:1]},
             "rating": None, "played": 1, "timezone_name": "UTC"},
            {"user_id": 2, "game_data": {"history": [loss]},
             "rating": 13, "played": 1, "timezone_name": "UTC"},
            {"user_id": 3, "game_data": {"history": wins},
             "rating": 250, "played": 5, "timezone_name": "UTC"},
            {"user_id": 4, "game_data": {"history": [self.win("2026-09-01")]},
             "rating": 50, "played": 1, "timezone_name": "UTC"},
        ])
        storage = Storage(pool, QuordleEngine(), clock=lambda: now)
        self.assertEqual(await storage.refresh_test_ratings(), 3)
        connection.executemany.assert_awaited_once_with(
            "update quordle_players set rating = $2, played = $3 where user_id = $1",
            [(1, 50, 1), (2, None, 1), (4, None, 1)],
        )
        self.assertIn("for update", connection.fetch.await_args.args[0])

    async def test_rating_ages_without_new_moves_at_local_six(self) -> None:
        """Рейтинг меняется в 06:00 каждого игрока без записи профиля."""
        now = datetime(2026, 12, 11, 2, 59, tzinfo=timezone.utc)
        zone = "Europe/Moscow"
        old = self.win("2026-11-01")
        recent = self.win("2026-12-09")
        loss = {**recent, "guesses": ["ПАРУС"] + ["АРГОН"] * 8}
        pool = MagicMock()
        pool.fetch = AsyncMock(return_value=[
            {"user_id": 1, "display_name": "Анна", "timezone_name": zone,
             "game_data": {"history": [old, recent]}},
            {"user_id": 2, "display_name": "Иван", "timezone_name": zone,
             "game_data": {"history": [old, loss]}},
            {"user_id": 3, "display_name": "Олег", "timezone_name": "UTC",
             "game_data": {"history": [old]}},
        ])
        storage = Storage(pool, QuordleEngine(), clock=lambda: now)
        before = await storage.rating(1)
        self.assertEqual([row["score"] for row in before], [100, 55, 50])
        self.assertEqual([row["rank"] for row in before], [1, 2, 3])

        now += timedelta(minutes=1)
        after = await storage.rating(1)
        self.assertEqual([row["name"] for row in after], ["Анна", "Олег"])
        self.assertEqual([row["score"] for row in after], [50, 50])
        self.assertEqual([row["played"] for row in after], [1, 1])
        self.assertEqual([row["rank"] for row in after], [1, 1])
        self.assertEqual([row["is_self"] for row in after], [True, False])
        pool.execute.assert_not_called()
        pool.acquire.assert_not_called()

    async def test_rating_includes_self_outside_top_ten(self) -> None:
        """Десятка лидеров с одинаковым местом не скрывает строку игрока."""
        now = datetime(2026, 12, 11, 12, tzinfo=timezone.utc)
        wins = [
            self.win((now.date() - timedelta(days=days)).isoformat())
            for days in range(31, 0, -1)
        ]
        wins[0]["guesses"] = ["АРГОН"] * 5 + wins[0]["answers"]
        pool = MagicMock()
        pool.fetch = AsyncMock(return_value=[
            {"user_id": uid, "display_name": str(uid), "timezone_name": "UTC",
             "game_data": {"history": wins if uid != 12 else wins[-1:]}}
            for uid in range(12, 0, -1)
        ])
        storage = Storage(pool, QuordleEngine(), clock=lambda: now)
        rows = await storage.rating(12)
        self.assertEqual([row["name"] for row in rows], [
            "1", "2", "3", "4", "5", "6", "7", "8", "9", "10", "12",
        ])
        self.assertEqual([row["rank"] for row in rows], [1] * 10 + [2])
        self.assertTrue(rows[-1]["is_self"])
        for row in rows:
            self.assertEqual(set(row), {
                "rank", "name", "played", "score", "is_self", "details",
            })
            played = 1 if row["is_self"] else 30
            self.assertEqual(row["played"], played)
            self.assertEqual(row["details"], {
                "wins": played,
                "average": 4.0,
                "best_streak": played,
                "points": 45 * played,
                "bonus": 5 if row["is_self"] else 50,
            })
            types = {key: type(val) for key, val in row["details"].items()}
            self.assertEqual(types, {
                "wins": int,
                "average": float,
                "best_streak": int,
                "points": int,
                "bonus": int,
            })
            self.assertEqual(row["score"], 50 if row["is_self"] else 1400)

    async def test_refresh_rejects_other_database(self) -> None:
        """Не читает и не меняет профили за пределами тестовой базы."""
        connection = MagicMock()
        connection.fetchval = AsyncMock(return_value="other_database")
        connection.fetch = AsyncMock()
        connection.executemany = AsyncMock()
        pool = MagicMock()
        pool.acquire.return_value.__aenter__.return_value = connection
        with self.assertRaises(RuntimeError):
            await Storage(pool, QuordleEngine()).refresh_test_ratings()
        connection.fetch.assert_not_awaited()
        connection.executemany.assert_not_awaited()


class DailyGuardTest(unittest.IsolatedAsyncioTestCase):
    """Проверяет запрет повторной партии до записи профиля."""

    async def test_old_next_call_never_writes_to_database(self) -> None:
        """Старые клиенты не открывают дополнительную партию."""
        pool = MagicMock()
        storage = Storage(pool, QuordleEngine())
        with self.assertRaises(GameError) as declined:
            await storage.operate(
                Player(42, "Автотест"), "next", {"revision": 12}
            )
        self.assertEqual((declined.exception.code, declined.exception.status), (
            "daily_limit", 409,
        ))
        pool.acquire.assert_not_called()


@unittest.skipUnless(
    os.getenv("QUORDLE_RUN_DB_TESTS") == "1", "Требуется выделенный Docker PostgreSQL"
)
class DatabaseTest(unittest.IsolatedAsyncioTestCase):
    """Тестирует сохранение на отдельном синтетическом профиле."""

    async def asyncSetUp(self) -> None:
        """Подключает только базу локального стенда и выбирает синтетический ID."""
        from dotenv import dotenv_values

        config = dotenv_values(PG_FILE, interpolate=False)
        self.pool = await asyncpg.create_pool(
            host="127.0.0.1",
            port=55492,
            database=TEST_DATABASE,
            user="quordle_test",
            password=config["POSTGRES_PASSWORD"],
            init=initialise_connection,
            min_size=1,
            max_size=3,
            timeout=5,
        )
        self.clock = datetime(2026, 11, 24, 12, tzinfo=timezone.utc)
        self.storage = Storage(self.pool, QuordleEngine(), clock=lambda: self.clock)
        await self.storage.initialise_test_database()
        self.player = Player(-(uuid4().int % (1 << 50) + 100), "Автотест")

    async def asyncTearDown(self) -> None:
        """Удаляет только запись тестового профиля и закрывает пул."""
        async with self.pool:
            await self.pool.execute(
                "delete from quordle_players where user_id = $1", self.player.user_id
            )

    async def test_state_duplicate_partial_and_local_rollover(self) -> None:
        """Восстанавливает единственную партию и открывает новую в местные 06:00."""
        player = self.player
        operate = self.storage.operate
        first = await operate(player, "state", {"timezone": "Asia/Yerevan"})
        self.assertEqual(first["expires_at"], "2026-11-25T02:00:00Z")
        self.assertTrue(all(board["answer"] is None for board in first["game"]["boards"]))
        self.assertNotIn("history", first)
        self.assertNotIn("deck", first)

        drafted = await operate(
            player, "draft", {"revision": first["revision"], "draft": "А С"}
        )
        restored = await operate(player, "state", {})
        self.assertEqual(restored["game"]["draft"], "А С")
        self.assertEqual(restored["revision"], drafted["revision"])
        with self.assertRaisesRegex(GameError, "словаре"):
            await operate(
                player, "guess", {"revision": restored["revision"], "word": "ЫЫЫЫЫ"}
            )
        game_data = await self.pool.fetchval(
            "select game_data from quordle_players where user_id = $1", player.user_id
        )
        answers = game_data["history"][-1]["answers"]
        payloads = [
            {"revision": restored["revision"], "word": answers[0], "request_id": str(uuid4())}
            for _ in range(2)
        ]
        concurrent = await asyncio.gather(
            *(operate(player, "guess", payload) for payload in payloads),
            return_exceptions=True,
        )
        self.assertEqual(sum(isinstance(x, RevisionConflict) for x in concurrent), 1)
        state = next(x for x in concurrent if isinstance(x, dict))
        accepted = payloads[concurrent.index(state)]
        replay = await operate(player, "guess", accepted)
        self.assertEqual(replay["game"]["attempts"], 1)
        self.assertEqual(replay["game"]["draft"], "")
        self.assertFalse(await self.storage.get_definition_permission(player.user_id, answers[0]))

        filler = next(word for word in ("ПАРУС", "КОШКА", "ГРУША", "ЛИМОН", "КНИГА")
                      if word not in answers)
        for word in answers[1:3] + [filler] * 6:
            state = await operate(
                player, "guess", {"revision": state["revision"], "word": word}
            )
        game = state["game"]
        self.assertEqual((game["status"], game["attempts"], game["solved"]), ("lost", 9, 3))
        self.assertEqual(game["result_score"], 15)
        self.assertEqual([len(x["rows"]) for x in game["boards"]], [1, 2, 3, 9])
        self.assertEqual(state["stats"]["played"], 1)
        self.assertEqual(state["stats"]["wins"], 0)
        self.assertEqual(state["stats"]["solved_words"], 3)
        can_define = self.storage.get_definition_permission
        for board in game["boards"]:
            self.assertTrue(await can_define(player.user_id, board["answer"]))
        self.assertFalse(await can_define(player.user_id, filler))
        with self.assertRaises(GameError) as declined:
            await operate(player, "next", {"revision": state["revision"]})
        self.assertEqual((declined.exception.code, declined.exception.status), (
            "daily_limit", 409,
        ))
        next_start = datetime(2026, 11, 25, 2, tzinfo=timezone.utc)
        self.clock = next_start - timedelta(seconds=1)
        still_finished = await operate(player, "state", {})
        self.assertEqual(still_finished["game"], game)
        self.assertEqual(still_finished["revision"], state["revision"])
        self.clock = next_start
        with self.assertRaises(GameError) as stale:
            await operate(player, "guess", accepted)
        self.assertEqual(stale.exception.code, "day_changed")
        new = await operate(player, "state", {})
        self.assertEqual(new["game"]["attempts"], 0)
        self.assertEqual(new["game"]["id"], "2026-11-25:0")
        self.assertEqual(new["revision"], state["revision"] + 1)
        with self.assertRaises(RevisionConflict):
            await operate(player, "guess", accepted)
        self.assertEqual((await operate(player, "state", {}))["game"], new["game"])
        for answer in answers:
            self.assertFalse(await can_define(player.user_id, answer))

    async def test_first_game_uses_browser_zone_before_dealing(self) -> None:
        """Сохраняет часовой пояс до выбора даты и не откатывает прогресс."""
        self.clock = datetime(2026, 11, 24, 4, 30, tzinfo=timezone.utc)
        operate = self.storage.operate
        first = await operate(self.player, "state", {"timezone": "Pacific/Honolulu"})
        self.assertEqual(first["day"], "2026-11-23")
        self.assertEqual(first["expires_at"], "2026-11-24T16:00:00Z")
        same = await operate(self.player, "state", {})
        self.assertEqual(same["game"], first["game"])
        self.assertEqual(same["settings"]["timezone"], "Pacific/Honolulu")
        other = await operate(
            self.player, "state", {"timezone": "Pacific/Kiritimati"}
        )
        self.assertEqual(other["game"]["id"], "2026-11-24:0")
        returning = await operate(
            self.player, "state", {"timezone": "Pacific/Honolulu"}
        )
        self.assertEqual(returning["game"], other["game"])
        self.assertEqual(returning["expires_at"], "2026-11-25T16:00:00Z")
