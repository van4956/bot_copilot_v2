"""Лёгкий Telegram-клиент КВОРДЛИ без polling и повторных отправок."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from types import TracebackType
from typing import Any, Literal

import aiohttp

_REQUEST_TIMEOUT = 10
_RETRY_FALLBACK = 60


class TelegramClientError(RuntimeError):
    """Безопасная ошибка без токена и тела ответа Telegram."""


@dataclass(frozen=True, slots=True)
class BotIdentity:
    """Поля для сверки личности бота перед запуском API."""

    id: int
    username: str | None
    is_bot: bool


@dataclass(frozen=True, slots=True)
class ReminderDelivery:
    """Подтверждённый исход или неопределённая доставка напоминания."""

    outcome: Literal["sent", "blocked", "retry", "failed"]
    retry_after: int | None = None


class TelegramClient:
    """Вызывает только getMe и sendMessage через одну HTTP-сессию."""

    def __init__(self, token: str) -> None:
        """Сохраняет токен для фиксированного HTTPS-адреса Bot API."""
        if not isinstance(token, str) or not re.fullmatch(
            r"[1-9][0-9]{0,15}:[A-Za-z0-9_-]+", token
        ):
            raise TelegramClientError("Некорректный токен Telegram.")
        self._base_url = f"https://api.telegram.org/bot{token}"
        self._session: aiohttp.ClientSession | None = None

    async def __aenter__(self) -> TelegramClient:
        """Открывает сессию без запросов к Telegram."""
        if self._session is not None:
            raise TelegramClientError("Сессия Telegram уже открыта.")
        self._session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=_REQUEST_TIMEOUT),
            trust_env=False,
        )
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Закрывает сессию даже при прерванном запуске API."""
        session, self._session = self._session, None
        if session is not None:
            await session.close()

    async def _post(
        self, method: Literal["getMe", "sendMessage"], payload: dict[str, Any]
    ) -> tuple[int | None, dict[str, Any]]:
        """Делает ровно одну попытку, не передавая наружу сетевые ошибки."""
        session = self._session
        if session is None:
            raise TelegramClientError("Сессия Telegram не открыта.")
        try:
            async with session.post(
                f"{self._base_url}/{method}",
                json=payload,
                allow_redirects=False,
            ) as response:
                if response.status not in (200, 429):
                    return response.status, {}
                try:
                    data = await response.json(content_type=None)
                except (aiohttp.ClientError, ValueError):
                    data = {}
                return response.status, data if isinstance(data, dict) else {}
        except (aiohttp.ClientError, asyncio.TimeoutError, TimeoutError):
            return None, {}

    async def get_me(self) -> BotIdentity:
        """Читает и проверяет обязательные поля успешного getMe."""
        status, data = await self._post("getMe", {})
        result = data.get("result")
        if not (status == 200 and data.get("ok") is True):
            result = None
        if isinstance(result, dict):
            user_id = result.get("id")
            username = result.get("username")
            is_bot = result.get("is_bot")
            if (
                type(user_id) is int and user_id > 0
                and (username is None or isinstance(username, str))
                and type(is_bot) is bool
            ):
                return BotIdentity(user_id, username, is_bot)
        raise TelegramClientError(
            "Не удалось подтвердить личность бота Telegram."
        )

    async def send_message(
        self, chat_id: int, text: str, reply_markup: dict[str, Any]
    ) -> ReminderDelivery:
        """Отправляет напоминание без повтора при неопределённом результате."""
        status, data = await self._post(
            "sendMessage",
            {"chat_id": chat_id, "text": text, "reply_markup": reply_markup},
        )
        if status == 200 and data.get("ok") is True and isinstance(
            data.get("result"), dict
        ):
            return ReminderDelivery("sent")
        if status == 403:
            return ReminderDelivery("blocked")
        if status == 429:
            parameters = data.get("parameters")
            delay = (
                parameters.get("retry_after")
                if isinstance(parameters, dict)
                else None
            )
            if type(delay) is not int or not 1 <= delay <= 86_400:
                delay = _RETRY_FALLBACK
            return ReminderDelivery("retry", delay)
        return ReminderDelivery("failed")
