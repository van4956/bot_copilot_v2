"""Настройки и проверка личности изолированного тестового бота."""

import os
from pathlib import Path
from typing import Any, Protocol

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[2]
ENV_FILE = ROOT / "local_testing" / ".env.test.local"
USERNAME = "tg_template_test_bot"


class DemoError(Exception):
    """Ошибка с сообщением без секретов и персональных данных."""


class _IdentityClient(Protocol):
    """Общий для polling и HTTP-клиента запрос личности бота."""

    async def get_me(self) -> Any:
        """Возвращает идентификатор, имя и признак бота Telegram."""
        ...


def _test_settings() -> dict[str, str | None]:
    """Читает только фиксированный файл настроек тестового стенда."""
    if (
        os.getenv("APP_ENV", "test") != "test"
        or ENV_FILE.resolve() != ENV_FILE
    ):
        raise DemoError("Разрешены только локальные настройки тестовой среды.")
    values = dotenv_values(ENV_FILE, interpolate=False)
    if values.get("APP_ENV") != "test":
        raise DemoError("Не найден корректный локальный тестовый файл.")
    return values


def load_test_identity() -> tuple[str, int, set[int]]:
    """Возвращает токен, ожидаемый ID и список допущенных к стенду игроков."""
    values = _test_settings()
    token = values.get("BOT_TOKEN_TEST") or ""
    expected = values.get("EXPECTED_TEST_BOT_ID") or ""
    username = (values.get("EXPECTED_TEST_BOT_USERNAME") or "").lstrip("@")
    if not (
        expected.isascii()
        and expected.isdigit()
        and token.partition(":")[0] == expected
        and username.lower() == USERNAME
    ):
        raise DemoError("Не подтверждены параметры тестового бота.")
    try:
        users = {
            int(item.strip())
            for name in ("OWNER", "ADMIN_LIST")
            for item in (values.get(name) or "").split(",")
            if item.strip()
        }
    except ValueError:
        raise DemoError("Некорректный список пользователей.") from None
    if not users or min(users) <= 0:
        raise DemoError("Нужен непустой список тестовых пользователей.")
    return token, int(expected), users


async def verify_test_bot(bot: _IdentityClient, expected_id: int) -> None:
    """Сверяет ID и имя реального бота до запуска сервисов."""
    try:
        identity = await bot.get_me()
    except Exception:
        raise DemoError("Не удалось подтвердить тестового бота.") from None
    if (
        not identity.is_bot or identity.id != expected_id
        or (identity.username or "").lower() != USERNAME
    ):
        raise DemoError("Telegram вернул другого бота, запуск отменён.")
