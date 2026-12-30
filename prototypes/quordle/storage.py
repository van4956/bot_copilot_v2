"""Хранилище партий КВОРДЛИ в отдельной базе PostgreSQL."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import asyncpg

from prototypes.wordli.engine import rank_participants

from .engine import GameError, QuordleEngine

TEST_DATABASE = "copilot_quordle_test"
DEFAULT_TIMEZONE = "Europe/Moscow"
DAY_START = time(6)
REMINDER_GRACE = timedelta(minutes=10)

SCHEMA = """
-- профили, рейтинг и настройки принадлежат только квордли
create table if not exists quordle_players (
    user_id bigint primary key,
    display_name text not null,
    locale text not null default 'ru',
    game_data jsonb not null default '{}',
    revision bigint not null default 0,
    rating integer,
    played integer not null default 0,
    reminders_enabled boolean not null default false,
    timezone_name text not null default 'Europe/Moscow',
    reminded_on date
);
create index if not exists quordle_rating_idx
    on quordle_players (rating desc, played desc) where rating is not null;
"""


def validate_timezone(value: Any) -> str:
    """Принимает только известное имя часового пояса IANA."""
    if not isinstance(value, str) or not 1 <= len(value) <= 100:
        raise GameError("invalid_timezone", "Неизвестный часовой пояс.")
    try:
        return ZoneInfo(value).key
    except (ValueError, ZoneInfoNotFoundError):
        raise GameError("invalid_timezone", "Неизвестный часовой пояс.") from None


@dataclass(frozen=True, slots=True)
class Player:
    """Минимальные сведения из подписанного Telegram-профиля."""

    user_id: int
    name: str
    locale: str = "ru"


@dataclass(frozen=True, slots=True)
class ReminderClaim:
    """Связывает ответ Telegram с одной попыткой утренней рассылки."""

    user_id: int
    locale: str
    day: date
    token: str


def _utc(now: datetime) -> datetime:
    """Проверяет и переводит серверное время в UTC."""
    if now.utcoffset() is None:
        raise ValueError("Нужны часы с часовым поясом.")
    return now.astimezone(timezone.utc)


def _day_start(day: date, zone: ZoneInfo) -> datetime:
    """Возвращает местные 06:00 указанной даты в UTC."""
    return datetime.combine(day, DAY_START, zone).astimezone(timezone.utc)


def _game_period(
    now: datetime, zone_name: str, profile: dict[str, Any]
) -> tuple[date, datetime]:
    """Определяет дату и срок партии, не откатывая уже открытый день."""
    now = _utc(now)
    try:
        zone = ZoneInfo(zone_name)
    except (ValueError, ZoneInfoNotFoundError):
        zone = ZoneInfo(DEFAULT_TIMEZONE)
    day = now.astimezone(zone).date()
    if now < _day_start(day, zone):
        day -= timedelta(days=1)
    history = profile.get("history", [])
    if history:
        latest = history[-1]["day"]
        # При смене пояса и переходе с UTC сохраняем законно открытую партию.
        limit = now.date() + timedelta(days=1)
        if day.isoformat() < latest <= limit.isoformat():
            day = date.fromisoformat(latest)
    return day, _day_start(day + timedelta(days=1), zone)


def _timestamp(value: datetime) -> str:
    """Форматирует время UTC для игрового клиента."""
    return value.isoformat().replace("+00:00", "Z")


def _reminder_day(now: datetime, zone_name: str) -> date | None:
    """Открывает рассылку в местные 06:00, с допуском для повторов."""
    now = _utc(now)
    try:
        zone = ZoneInfo(zone_name)
    except (ValueError, ZoneInfoNotFoundError):
        return None
    day = now.astimezone(zone).date()
    start = _day_start(day, zone)
    if start <= now <= start + REMINDER_GRACE:
        return day
    return None


class RevisionConflict(GameError):
    """Передаёт актуальное состояние при повторном или устаревшем запросе."""

    def __init__(self, state: dict[str, Any]) -> None:
        """Сохраняет актуальные данные для восстановления экрана."""
        super().__init__("revision_conflict", "Партия обновилась.", 409)
        self.state = state


class Storage:
    """Сериализует изменения профиля и сохраняет общие ходы атомарно."""

    def __init__(
        self,
        pool: asyncpg.Pool,
        engine: QuordleEngine,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Принимает выделенное подключение и игровой движок."""
        self.pool = pool
        self.engine = engine
        self._clock = clock if clock is not None else lambda: datetime.now(timezone.utc)

    async def initialise_test_database(self) -> None:
        """Создаёт таблицы только в явно выделенной тестовой базе."""
        async with self.pool.acquire() as connection, connection.transaction():
            database = await connection.fetchval("select current_database()")
            if database != TEST_DATABASE:
                raise RuntimeError("Схема доступна только тестовой базе КВОРДЛИ.")
            await connection.execute("select pg_advisory_xact_lock(52741368)")
            await connection.execute(SCHEMA)

    async def refresh_test_ratings(self) -> int:
        """Обновляет сохранённый рейтинг, не меняя историю и настройки."""
        async with self.pool.acquire() as connection, connection.transaction():
            if await connection.fetchval("select current_database()") != TEST_DATABASE:
                raise RuntimeError("Пересчёт доступен только тестовой базе КВОРДЛИ.")
            rows = await connection.fetch(
                """
                -- блокируем профили, чтобы не затереть результат нового хода
                select
                    user_id,
                    game_data,
                    timezone_name,
                    rating,
                    played
                from quordle_players
                where played > 0 or rating is not null
                order by user_id
                for update
                """
            )
            updates = []
            now = self._clock()
            for row in rows:
                profile = row["game_data"]
                today, _ = _game_period(now, row["timezone_name"], profile)
                stats = self.engine.stats(profile, today)
                if (row["rating"], row["played"]) != (stats["score"], stats["played"]):
                    updates.append((row["user_id"], stats["score"], stats["played"]))
            if updates:
                await connection.executemany(
                    "update quordle_players set rating = $2, played = $3 where user_id = $1",
                    updates,
                )
            return len(updates)

    @staticmethod
    def settings_state(row: asyncpg.Record) -> dict[str, Any]:
        """Преобразует настройки БД в формат интерфейса."""
        return {
            "enabled": row["reminders_enabled"],
            "timezone": row["timezone_name"],
        }

    async def operate(
        self,
        player: Player,
        operation: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Загружает или меняет одну игровую партию под блокировкой."""
        if operation == "next":
            raise GameError("daily_limit", "На сегодня доступна одна партия.", 409)
        zone = (
            validate_timezone(payload["timezone"])
            if operation == "state" and "timezone" in payload
            else None
        )
        async with self.pool.acquire() as connection, connection.transaction():
            await connection.execute(
                """
                -- создаём профиль при первом открытии и поддерживаем имя
                insert into quordle_players (user_id, display_name, locale, timezone_name)
                values ($1, $2, $3, coalesce($4, 'Europe/Moscow'))
                on conflict (user_id) do update set
                    display_name = excluded.display_name, locale = excluded.locale,
                    timezone_name = coalesce($4, quordle_players.timezone_name)
                """,
                player.user_id,
                player.name,
                player.locale,
                zone,
            )
            row = await connection.fetchrow(
                "select * from quordle_players where user_id = $1 for update",
                player.user_id,
            )
            game_data = row["game_data"]
            # Служебная заявка не превращает пустой игровой профиль в начатый.
            reminder = game_data.pop("reminder", None)
            now = _utc(self._clock())
            today, expires = _game_period(now, row["timezone_name"], game_data)
            revision = row["revision"]
            calendar = {
                "settings": self.settings_state(row),
                "expires_at": _timestamp(expires),
                "server_time": _timestamp(now),
            }
            history = game_data.get("history", [])
            if operation != "state" and (
                not history or history[-1]["day"] != today.isoformat()
            ):
                raise GameError("day_changed", "Откройте актуальную партию.", 409)
            request_id = payload.get("request_id")
            if request_id and game_data.get("last_request") == [operation, request_id]:
                return self.engine.public_state(game_data, today) | calendar | {
                    "revision": revision,
                }
            if operation == "state":
                previous_count = len(history)
                state = self.engine.bootstrap(game_data, today)
                if len(game_data["history"]) != previous_count:
                    revision += 1
                    game_data.pop("last_request", None)
            elif (
                type(payload.get("revision")) is not int
                or payload["revision"] != revision
            ):
                raise RevisionConflict(
                    self.engine.public_state(game_data, today)
                    | calendar | {"revision": revision}
                )
            elif operation == "guess":
                state = self.engine.submit(game_data, payload.get("word"), today)
                revision += 1
            elif operation == "draft":
                previous = self.engine.public_state(game_data, today)
                state = self.engine.set_draft(game_data, payload.get("draft"), today)
                revision += state["game"]["draft"] != previous["game"]["draft"]
            else:
                raise GameError("not_found", "Неизвестная игровая операция.", 404)
            if request_id:
                game_data["last_request"] = [operation, request_id]
            stats = state["stats"]
            if reminder is not None:
                game_data["reminder"] = reminder
            await connection.execute(
                """
                -- игровой снимок и таблица результатов обновляются вместе
                update quordle_players
                set game_data = $2, revision = $3, rating = $4, played = $5
                where user_id = $1
                """,
                player.user_id,
                game_data,
                revision,
                stats["score"],
                stats["played"],
            )
            return state | calendar | {"revision": revision}

    async def get_definition_permission(self, user_id: int, word: str) -> bool:
        """Проверяет доступ к раскрытому ответу текущего результата игрока."""
        row = await self.pool.fetchrow(
            "select game_data, timezone_name from quordle_players where user_id = $1",
            user_id,
        )
        if not row:
            return False
        today, _ = _game_period(self._clock(), row["timezone_name"], row["game_data"])
        return self.engine.can_define(row["game_data"], word, today)

    async def update_settings(
        self, player: Player, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """Читает или меняет добровольные напоминания и локальные часы."""
        enabled = payload.get("enabled")
        if "enabled" in payload and type(enabled) is not bool:
            raise GameError("invalid_settings", "Неверная настройка напоминаний.")
        zone = validate_timezone(payload["timezone"]) if "timezone" in payload else None
        if "timezone" not in payload and "enabled" not in payload:
            row = await self.pool.fetchrow(
                "select * from quordle_players where user_id = $1",
                player.user_id,
            )
            if row is None:
                return {"enabled": False, "timezone": DEFAULT_TIMEZONE}
            return self.settings_state(row)
        row = await self.pool.fetchrow(
            """
            -- изменение предпочтений не меняет черновик и ревизию партии
            insert into quordle_players
                (user_id, display_name, locale, reminders_enabled, timezone_name)
            values ($1, $2, $3, coalesce($4, false), coalesce($5, 'Europe/Moscow'))
            on conflict (user_id) do update set
                reminders_enabled = coalesce($4, quordle_players.reminders_enabled),
                timezone_name = coalesce($5, quordle_players.timezone_name)
            returning reminders_enabled, timezone_name
            """,
            player.user_id,
            player.name,
            player.locale,
            enabled,
            zone,
        )
        return self.settings_state(row)

    async def rating(self, user_id: int) -> list[dict[str, Any]]:
        """Возвращает топ-10 и место игрока по актуальным игровым дням."""
        rows = await self.pool.fetch(
            """
            -- кеш может устареть без нового хода, колода для расчёта не нужна
            select user_id, display_name, timezone_name, game_data - 'deck' as game_data
            from quordle_players
            where user_id > 0 and jsonb_typeof(game_data) = 'object'
            """
        )
        now = self._clock()
        participants = []
        for row in rows:
            profile = row["game_data"]
            if not isinstance(profile, dict):
                continue
            try:
                today, _ = _game_period(now, row["timezone_name"], profile)
                stats = self.engine.stats(profile, today, include_rating_details=True)
            except (KeyError, IndexError, TypeError, ValueError):
                # Повреждённая история не должна закрывать доску остальным.
                continue
            if stats["score"] is None:
                continue
            participants.append({
                "user_id": row["user_id"],
                "name": row["display_name"],
                "played": stats["rating_played"],
                "score": stats["score"],
                "details": stats["details"],
                "is_self": row["user_id"] == user_id,
            })
        rank_participants(participants)
        return [
            {key: value for key, value in row.items() if key != "user_id"}
            for index, row in enumerate(participants)
            if index < 10 or row["is_self"]
        ]

    async def reminder_candidates(
        self, now: datetime, allowed: set[int] | None
    ) -> list[int]:
        """Выбирает кандидатов без резервирования и без чужих тестеров."""
        players = await self.pool.fetch(
            """
            select user_id, timezone_name from quordle_players
            where reminders_enabled and user_id > 0
                and ($1::bigint[] is null or user_id = any($1))
            order by user_id
            """,
            None if allowed is None else sorted(allowed),
        )
        return [
            p["user_id"] for p in players
            if _reminder_day(now, p["timezone_name"])
        ]

    async def claim_reminder(
        self, user_id: int, now: datetime, allowed: set[int] | None
    ) -> ReminderClaim | None:
        """Перед отправкой атомарно резервирует одного согласившегося игрока."""
        if user_id <= 0 or (allowed is not None and user_id not in allowed):
            return None
        async with self.pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                """
                select locale, timezone_name, game_data, reminded_on, revision
                from quordle_players where user_id = $1 and reminders_enabled
                for update
                """,
                user_id,
            )
            if not row:
                return None
            zone = row["timezone_name"]
            day = _reminder_day(now, zone)
            if not day or (row["reminded_on"] and row["reminded_on"] >= day):
                return None
            profile = dict(row["game_data"])
            today, _ = _game_period(now, zone, profile)
            if today != day or self.engine.first_game_completed(profile, day):
                return None
            previous = profile.pop("reminder", {})
            attempts = 0
            if previous.get("day", "") > day.isoformat():
                return None
            if previous.get("day") == day.isoformat():
                attempts = previous["attempts"]
                if (
                    previous["status"] != "retry" or attempts >= 3
                    or previous.get("timezone", zone) != zone
                    or previous["retry_at"] > now.timestamp()
                ):
                    return None
            claim = ReminderClaim(user_id, row["locale"], day, uuid4().hex)
            previous_count = len(profile.get("history", []))
            state = self.engine.bootstrap(profile, day)
            revision = row["revision"]
            if len(profile["history"]) != previous_count:
                revision += 1
                profile.pop("last_request", None)
            profile["reminder"] = {
                "day": day.isoformat(), "timezone": zone, "token": claim.token,
                "status": "claimed", "attempts": attempts + 1,
            }
            # Воркер получит заявку только после фиксации новой партии.
            await conn.execute(
                """
                update quordle_players
                set game_data = $2, revision = $3, rating = $4, played = $5
                where user_id = $1
                """,
                user_id,
                profile,
                revision,
                state["stats"]["score"],
                state["stats"]["played"],
            )
            return claim

    async def finish_reminder(
        self, claim: ReminderClaim, status: str, retry_at: datetime | None = None
    ) -> None:
        """Записывает доставку только при подтверждении именно этого запроса."""
        if status not in {"sent", "retry", "blocked", "failed"}:
            raise ValueError("Неизвестный исход напоминания.")
        if status == "retry" and retry_at is None:
            raise ValueError("Не указан срок повторной попытки.")
        await self.pool.execute(
            """
            update quordle_players
            set game_data = jsonb_set(
                    game_data, '{reminder}', (game_data -> 'reminder') || $3::jsonb
                ),
                reminded_on = case when $4 then $5::date else reminded_on end,
                reminders_enabled = reminders_enabled and not $6
            where user_id = $1 and game_data -> 'reminder' ->> 'token' = $2
                and game_data -> 'reminder' ->> 'status' = 'claimed'
            """,
            claim.user_id, claim.token,
            {"status": status, "retry_at": retry_at.timestamp() if retry_at else None},
            status == "sent", claim.day, status == "blocked",
        )
