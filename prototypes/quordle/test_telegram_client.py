"""Проверки лёгкого Telegram-клиента без сети и настоящих токенов."""

import asyncio
import unittest
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp

from .telegram_client import (
    BotIdentity,
    ReminderDelivery,
    TelegramClient,
    TelegramClientError,
)

_FAKE_TOKEN = "12345:offline-test-token"
_MARKUP = {"inline_keyboard": [[
    {"text": "Играть", "web_app": {"url": "https://games.example/quordle/"}}
]]}
_TEXT = "Новая партия"


def _session(
    status: int = 200,
    data: Any = None,
    *,
    json_error: BaseException | None = None,
) -> MagicMock:
    """Подставляет один HTTP-ответ и записывает вызовы без обращения к сети."""
    response = SimpleNamespace(
        status=status,
        json=AsyncMock(return_value=data, side_effect=json_error),
    )
    request = MagicMock()
    request.__aenter__.return_value = response
    session = MagicMock()
    session.post.return_value = request
    session.close = AsyncMock()
    return session


class TelegramClientTests(unittest.IsolatedAsyncioTestCase):
    """Проверяет безопасное подтверждение личности и исходы уведомлений."""

    async def test_get_me_uses_protected_session(self) -> None:
        """Запрещает редиректы, вызывает getMe и закрывает сессию."""
        session = _session(200, {"ok": True, "result": {
            "id": 12345, "username": "test_quordle_bot", "is_bot": True,
        }})
        with patch(
            "prototypes.quordle.telegram_client.aiohttp.ClientSession",
            return_value=session,
        ) as factory:
            async with TelegramClient(_FAKE_TOKEN) as client:
                self.assertEqual(
                    await client.get_me(),
                    BotIdentity(12345, "test_quordle_bot", True),
                )
        factory.assert_called_once()
        self.assertEqual(factory.call_args.kwargs["timeout"].total, 10)
        self.assertIs(factory.call_args.kwargs["trust_env"], False)
        session.post.assert_called_once_with(
            f"https://api.telegram.org/bot{_FAKE_TOKEN}/getMe",
            json={},
            allow_redirects=False,
        )
        session.close.assert_awaited_once()

    async def test_get_me_rejects_errors_and_invalid_identity(self) -> None:
        """Неверный HTTP либо JSON не подтверждают личность Telegram."""
        result = {"id": 12345, "username": "test_quordle_bot", "is_bot": True}
        cases = [
            (302, {"ok": True, "result": result}),
            (401, {"ok": True, "result": result}),
            (200, {"ok": 1, "result": result}),
            (200, {"ok": True, "result": []}),
            (200, {"ok": True, "result": result | {"id": True}}),
            (200, {"ok": True, "result": result | {"username": False}}),
            (200, {"ok": True, "result": result | {"is_bot": "true"}}),
        ]
        for status, data in cases:
            with self.subTest(status=status, data=data):
                session = _session(status, data)
                with patch(
                    "prototypes.quordle.telegram_client.aiohttp.ClientSession",
                    return_value=session,
                ):
                    with self.assertRaises(TelegramClientError):
                        async with TelegramClient(_FAKE_TOKEN) as client:
                            await client.get_me()
                session.post.assert_called_once()
                session.close.assert_awaited_once()

    async def test_send_message_preserves_markup(self) -> None:
        """Передаёт текст и JSON клавиатуры ровно одним запросом."""
        session = _session(200, {"ok": True, "result": {"message_id": 1}})
        with patch(
            "prototypes.quordle.telegram_client.aiohttp.ClientSession",
            return_value=session,
        ):
            async with TelegramClient(_FAKE_TOKEN) as client:
                delivery = await client.send_message(456, _TEXT, _MARKUP)
        self.assertEqual(delivery, ReminderDelivery("sent"))
        session.post.assert_called_once_with(
            f"https://api.telegram.org/bot{_FAKE_TOKEN}/sendMessage",
            json={"chat_id": 456, "text": _TEXT, "reply_markup": _MARKUP},
            allow_redirects=False,
        )
        session.close.assert_awaited_once()

    async def test_send_message_maps_failures_without_retry(self) -> None:
        """403, 429 и сомнительный ответ имеют разные исходы доставки."""
        blocked = ReminderDelivery("blocked")
        failed = ReminderDelivery("failed")
        retry = ReminderDelivery("retry", 23)
        fallback = ReminderDelivery("retry", 60)
        bad_json = ValueError("unreadable JSON")
        cases = [
            (403, {}, None, blocked),
            (429, {"parameters": {"retry_after": 23}}, None, retry),
            (429, {"parameters": {"retry_after": True}}, None, fallback),
            (429, None, bad_json, fallback),
            (502, None, None, failed),
            (200, {"ok": False}, None, failed),
            (200, {"ok": True, "result": None}, None, failed),
            (200, None, bad_json, failed),
        ]
        for status, data, json_error, expected in cases:
            with self.subTest(status=status, data=data):
                session = _session(status, data, json_error=json_error)
                with patch(
                    "prototypes.quordle.telegram_client.aiohttp.ClientSession",
                    return_value=session,
                ):
                    async with TelegramClient(_FAKE_TOKEN) as client:
                        sent = await client.send_message(456, _TEXT, _MARKUP)
                self.assertEqual(sent, expected)
                session.post.assert_called_once()
                session.close.assert_awaited_once()

    async def test_transport_failures_are_safe_and_not_retried(self) -> None:
        """Сетевые ошибки не раскрывают URL и не вызывают повтор отправки."""
        errors = (
            asyncio.TimeoutError(_FAKE_TOKEN),
            aiohttp.ClientError(_FAKE_TOKEN),
        )
        for error in errors:
            with self.subTest(error_type=type(error)):
                session = _session()
                session.post.side_effect = error
                with patch(
                    "prototypes.quordle.telegram_client.aiohttp.ClientSession",
                    return_value=session,
                ):
                    async with TelegramClient(_FAKE_TOKEN) as client:
                        with self.assertRaises(TelegramClientError) as raised:
                            await client.get_me()
                        self.assertNotIn(_FAKE_TOKEN, str(raised.exception))
                        self.assertIsNone(raised.exception.__context__)
                        session.post.reset_mock()
                        sent = await client.send_message(456, _TEXT, _MARKUP)
                self.assertEqual(sent, ReminderDelivery("failed"))
                session.post.assert_called_once()
                session.close.assert_awaited_once()

    async def test_cancellation_is_not_hidden_and_session_closes(self) -> None:
        """Отмена запроса распространяется и не оставляет сессию открытой."""
        session = _session()
        session.post.side_effect = asyncio.CancelledError
        with patch(
            "prototypes.quordle.telegram_client.aiohttp.ClientSession",
            return_value=session,
        ):
            with self.assertRaises(asyncio.CancelledError):
                async with TelegramClient(_FAKE_TOKEN) as client:
                    await client.send_message(456, _TEXT, _MARKUP)
        session.post.assert_called_once()
        session.close.assert_awaited_once()

    def test_invalid_token_is_not_in_error_message(self) -> None:
        """Запрещает менять путь API через некорректный токен."""
        invalid = f"{_FAKE_TOKEN}/unexpected"
        with self.assertRaises(TelegramClientError) as raised:
            TelegramClient(invalid)
        self.assertNotIn(invalid, str(raised.exception))
