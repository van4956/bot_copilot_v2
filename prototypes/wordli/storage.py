"""Серверное сохранение Wordli в отдельных таблицах без моделей бота."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import unicodedata
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4
from weakref import WeakKeyDictionary, WeakValueDictionary
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import (
    JSON,
    BigInteger,
    Column,
    ForeignKey,
    MetaData,
    String,
    Table,
    column,
    select,
    table,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import RowMapping
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
)

from .bot_texts import normalize_game_locale
from .engine import (
    DAILY_LIMIT_MESSAGE,
    MAX_ATTEMPTS,
    MAX_GAMES_PER_DAY,
    MIN_RATED_GAMES,
    GameError,
    LocalGameEngine,
    normalize_draft,
    normalize_word,
)

wordli_metadata = MetaData()
logger = logging.getLogger(__name__)
_users_locale = table(
    "users", column("user_id", BigInteger), column("locale", String(150))
)
profiles_table = Table(
    "wordli_profiles",
    wordli_metadata,
    Column("user_id", BigInteger, primary_key=True, autoincrement=False),
    Column("history", JSON, nullable=False),
    Column("revision", BigInteger, nullable=False),
    Column("dictionary_id", String(128), nullable=False),
)
requests_table = Table(
    "wordli_requests",
    wordli_metadata,
    Column(
        "user_id",
        BigInteger,
        ForeignKey("wordli_profiles.user_id"),
        primary_key=True,
        autoincrement=False,
    ),
    Column("request_id", String(36), primary_key=True),
    Column("fingerprint", String(64), nullable=False),
    Column("response", JSON, nullable=False),
)
settings_table = Table(
    "wordli_settings",
    wordli_metadata,
    Column(
        "user_id",
        BigInteger,
        ForeignKey("wordli_profiles.user_id"),
        primary_key=True,
        autoincrement=False,
    ),
    Column("data", JSON, nullable=False),
)
DEFAULT_TIMEZONE = "Etc/GMT-4"
DAY_START = time(6)
REMINDER_GRACE = timedelta(minutes=10)
MAX_REMINDER_ATTEMPTS = 3


def validate_timezone(value: str) -> str:
    """Принимает существующий часовой пояс IANA без произвольных путей."""
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 100
        or value != value.strip()
        or value.startswith(("/", "."))
        or ".." in value.split("/")
        or "\\" in value
    ):
        raise GameError("invalid_timezone", "Неизвестный часовой пояс.")
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        raise GameError("invalid_timezone", "Неизвестный часовой пояс.") from None
    return value


def _stored_zone(data: dict[str, Any]) -> ZoneInfo:
    """Возвращает сохранённый пояс или резервный UTC+4."""
    try:
        return ZoneInfo(validate_timezone(data.get("timezone", DEFAULT_TIMEZONE)))
    except GameError:
        return ZoneInfo(DEFAULT_TIMEZONE)


def _day_start(day: date, zone: ZoneInfo) -> datetime:
    """Возвращает местные 06:00 указанной даты в UTC."""
    return datetime.combine(day, DAY_START, zone).astimezone(timezone.utc)


def _history_limit(now: datetime) -> date:
    """Допускает дату восточнее UTC, но не произвольное будущее."""
    return now.date() + timedelta(days=1)


def _game_period(
    now: datetime, zone: ZoneInfo, history: Any
) -> tuple[date, datetime]:
    """Сохраняет уже открытый день при смене пояса или переходе с UTC."""
    day = now.astimezone(zone).date()
    if now < _day_start(day, zone):
        day -= timedelta(days=1)
    limit = _history_limit(now).isoformat()
    day_key = day.isoformat()
    if isinstance(history, list):
        for record in history:
            key = record.get("day") if isinstance(record, dict) else None
            if isinstance(key, str) and day_key < key <= limit:
                try:
                    saved = date.fromisoformat(key)
                except ValueError:
                    continue
                if key == saved.isoformat():
                    day = saved
                    day_key = key
    return day, _day_start(day + timedelta(days=1), zone)


def _display_name(value: str) -> str:
    """Ограничивает публичное имя без управляющих и невидимых символов."""
    if not isinstance(value, str):
        return "Игрок"
    normalized = unicodedata.normalize("NFC", value)
    visible = "".join(
        letter
        for letter in normalized
        if unicodedata.category(letter) not in {"Cc", "Cf", "Cs"}
    )
    return " ".join(visible.split())[:128] or "Игрок"


def _settings_public(data: dict[str, Any]) -> dict[str, Any]:
    """Не выдаёт внутреннее расписание и Telegram ID клиента."""
    return {
        "timezone": data.get("timezone", DEFAULT_TIMEZONE),
        "reminder_enabled": data.get("reminder_enabled") is True,
    }


# SQLite не имеет SELECT FOR UPDATE; блокировки общие для экземпляров в loop.
_sqlite_locks: WeakKeyDictionary[
    asyncio.AbstractEventLoop,
    WeakValueDictionary[tuple[str, int], asyncio.Lock],
] = WeakKeyDictionary()


def _now() -> datetime:
    """Читает серверные часы в UTC."""
    return datetime.now(timezone.utc)


def _check_user(user_id: int) -> None:
    """Принимает только положительный Telegram ID пользователя."""
    if type(user_id) is not int or not 0 < user_id <= 2**63 - 1:
        raise GameError("invalid_user", "Некорректный пользователь.")


def _check_revision(revision: int) -> None:
    """Ограничивает ожидаемую версию состояния целым счётчиком."""
    if type(revision) is not int or not 0 <= revision <= 2**63 - 1:
        raise GameError("invalid_revision", "Некорректная версия партии.")


def _check_position(day: str, index: int) -> None:
    """Проверяет координаты партии до обращения к хранилищу."""
    if not isinstance(day, str):
        raise GameError("invalid_day", "Некорректный игровой день.")
    try:
        valid_day = date.fromisoformat(day)
    except ValueError:
        raise GameError("invalid_day", "Некорректный игровой день.") from None
    if valid_day.isoformat() != day:
        raise GameError("invalid_day", "Некорректный игровой день.")
    if type(index) is not int or not 0 <= index < MAX_GAMES_PER_DAY:
        raise GameError("invalid_index", "Некорректный номер партии.")


def _request_uuid(value: str) -> str:
    """Канонизирует обязательный UUID идемпотентной операции."""
    if not isinstance(value, str):
        raise GameError("invalid_request_id", "Некорректный ID запроса.")
    try:
        return str(UUID(value))
    except ValueError:
        raise GameError("invalid_request_id", "Некорректный ID запроса.") from None


def _version_conflict() -> GameError:
    """Сообщает о конфликте без потери серверного прогресса."""
    return GameError(
        "version_conflict",
        "Партия изменилась. Загрузите актуальное поле.",
        409,
    )


def _public_state(
    state: dict[str, Any], revision: int, expires_at: datetime
) -> dict[str, Any]:
    """Не отдаёт клиенту историю, из которой рассчитываются результаты."""
    return {key: value for key, value in state.items() if key != "history"} | {
        "revision": revision,
        "expires_at": _timestamp(expires_at),
    }


def _timestamp(value: datetime) -> str:
    """Кодирует время UTC в формате игрового API."""
    return value.isoformat().replace("+00:00", "Z")


class WordliStorage:
    """Хранит только серверные партии и личную статистику Wordli."""

    def __init__(
        self,
        db_engine: AsyncEngine,
        game_engine: LocalGameEngine,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Принимает проверенный снаружи движок БД; не открывает соединения."""
        if db_engine.dialect.name not in {"postgresql", "sqlite"}:
            raise ValueError("Поддерживаются только PostgreSQL и SQLite")
        self._database = db_engine
        self._rules = game_engine
        self._clock = clock if clock is not None else _now
        self._sessions = async_sessionmaker(db_engine, expire_on_commit=False)
        self._dialect = db_engine.dialect.name
        database = db_engine.url.database
        self._sqlite_identity = (
            str(Path(database).resolve())
            if database and database != ":memory:"
            else f"memory:{id(db_engine)}"
        )

    async def init_schema(self) -> None:
        """Создаёт только самостоятельные таблицы Wordli."""
        async with self._database.begin() as connection:
            await connection.run_sync(wordli_metadata.create_all)

    async def require_won_word(self, user_id: int, value: str) -> str:
        """Разрешает только отгаданное слово без записи и создания профиля."""
        _check_user(user_id)
        word = normalize_word(value)
        async with self._sessions() as session:
            profile = (
                await session.execute(
                    select(
                        profiles_table.c.history, profiles_table.c.dictionary_id
                    ).where(profiles_table.c.user_id == user_id)
                )
            ).mappings().one_or_none()
        if profile is not None:
            # migrate_history здесь — чистая проверка копии, а не миграция БД.
            records = self._rules.migrate_history(
                profile["history"],
                profile["dictionary_id"],
                _history_limit(self._clock_now()),
            )
            if any(
                record["answer"] == word
                and record["guesses"]
                and record["guesses"][-1] == word
                for record in records
            ):
                return word
        raise GameError(
            "word_not_revealed", "Значение доступно после отгадывания слова.", 403
        )

    async def user_locale(self, user_id: int) -> str:
        """Читает язык бота без создания профиля или изменения его настроек."""
        _check_user(user_id)
        try:
            async with self._sessions() as session:
                value = await session.scalar(
                    select(_users_locale.c.locale).where(
                        _users_locale.c.user_id == user_id
                    )
                )
        except DBAPIError as error:
            code = getattr(error.orig, "sqlstate", None) or getattr(
                error.orig, "pgcode", None
            )
            missing_sqlite_table = self._dialect == "sqlite" and str(
                error.orig
            ).casefold() in {"no such table: users", "no such table: main.users"}
            if code not in {"42P01", "42501"} and not missing_sqlite_table:
                raise
            logger.warning(
                "Таблица или права чтения языка пользователя недоступны; "
                "напоминание будет на русском языке"
            )
            return "ru"
        if value is None:
            return "ru"
        try:
            return normalize_game_locale(value)
        except ValueError:
            logger.warning("Некорректная локаль пользователя; используется русский")
            return "ru"

    def _clock_now(self) -> datetime:
        """Использует только осведомлённые о часовом поясе серверные часы."""
        value = self._clock()
        if not isinstance(value, datetime) or value.utcoffset() is None:
            raise ValueError("Серверные часы должны включать часовой пояс")
        return value.astimezone(timezone.utc)

    @asynccontextmanager
    async def _serialized(self, user_id: int) -> AsyncIterator[None]:
        """Сериализует SQLite-запросы пользователя внутри одного процесса."""
        if self._dialect != "sqlite":
            yield
            return
        loop = asyncio.get_running_loop()
        registry = _sqlite_locks.setdefault(loop, WeakValueDictionary())
        key = (self._sqlite_identity, user_id)
        lock = registry.get(key)
        if lock is None:
            lock = asyncio.Lock()
            registry[key] = lock
        async with lock:
            yield

    async def _profile(
        self, session: AsyncSession, user_id: int, now: datetime
    ) -> RowMapping:
        """Блокирует профиль PostgreSQL и безопасно создаёт новый при гонке."""
        query = (
            select(profiles_table)
            .where(profiles_table.c.user_id == user_id)
            .with_for_update()
        )
        profile = (await session.execute(query)).mappings().one_or_none()
        if profile is None:
            insert = pg_insert if self._dialect == "postgresql" else sqlite_insert
            create = insert(profiles_table).values(
                user_id=user_id,
                history=[],
                revision=0,
                dictionary_id=self._rules.dictionary_id,
            )
            await session.execute(
                create.on_conflict_do_nothing(index_elements=[profiles_table.c.user_id])
            )
            profile = (await session.execute(query)).mappings().one()
        if profile["dictionary_id"] != self._rules.dictionary_id:
            history = self._rules.migrate_history(
                profile["history"], profile["dictionary_id"], _history_limit(now)
            )
            changed = await session.execute(
                update(profiles_table)
                .where(
                    profiles_table.c.user_id == user_id,
                    profiles_table.c.revision == profile["revision"],
                )
                .values(
                    history=history,
                    dictionary_id=self._rules.dictionary_id,
                    revision=profile["revision"] + 1,
                )
            )
            if changed.rowcount != 1:
                raise _version_conflict()
            profile = (await session.execute(query)).mappings().one()
        return profile

    async def _save(
        self,
        session: AsyncSession,
        profile: RowMapping,
        history: list,
    ) -> int:
        """Обновляет историю вместе с версией либо отклоняет конфликт."""
        if history == profile["history"]:
            return profile["revision"]
        revision = profile["revision"] + 1
        result = await session.execute(
            update(profiles_table)
            .where(
                profiles_table.c.user_id == profile["user_id"],
                profiles_table.c.revision == profile["revision"],
            )
            .values(history=history, revision=revision)
        )
        if result.rowcount != 1:
            raise _version_conflict()
        return revision

    async def bootstrap(
        self, user_id: int, *, timezone_name: str | None = None
    ) -> dict[str, Any]:
        """Восстанавливает только серверную историю указанного пользователя."""
        _check_user(user_id)
        if timezone_name is not None:
            timezone_name = validate_timezone(timezone_name)
        async with self._serialized(user_id):
            async with self._sessions.begin() as session:
                now = self._clock_now()
                profile = await self._profile(session, user_id, now)
                row = await self._settings_row(session, user_id)
                data = row["data"]
                if timezone_name is not None and data.get("timezone") != timezone_name:
                    data = data | {"timezone": timezone_name}
                    await session.execute(
                        update(settings_table)
                        .where(settings_table.c.user_id == user_id)
                        .values(data=data)
                    )
                today, expires = _game_period(
                    now, _stored_zone(data), profile["history"]
                )
                state = self._rules.bootstrap(
                    profile["history"], today=today, player_id=user_id
                )
                revision = await self._save(session, profile, state["history"])
                return _public_state(state, revision, expires)

    async def submit(
        self,
        user_id: int,
        day: str,
        index: int,
        guess: str,
        revision: int,
        request_id: str,
    ) -> dict[str, Any]:
        """Записывает допустимый ход атомарно с результатом его UUID."""
        if not isinstance(guess, str) or len(guess) > 64:
            raise GameError("invalid_word", "Введите слово из пяти букв.")
        return await self._change(
            user_id,
            "guess",
            {"day": day, "index": index, "guess": guess},
            revision,
            request_id,
        )

    async def next_game(
        self,
        user_id: int,
        day: str,
        index: int,
        revision: int,
        request_id: str,
    ) -> dict[str, Any]:
        """Отклоняет устаревший запрос на вторую партию без записи в БД."""
        _check_user(user_id)
        _check_position(day, index)
        _check_revision(revision)
        _request_uuid(request_id)
        raise GameError("daily_limit", DAILY_LIMIT_MESSAGE, 409)

    async def set_draft(
        self,
        user_id: int,
        day: str,
        index: int,
        revision: int,
        draft: str,
    ) -> dict[str, Any]:
        """Сохраняет незавершённый ввод без расходования попытки."""
        draft = normalize_draft(draft)
        return await self._change(
            user_id,
            "draft",
            {"day": day, "index": index, "draft": draft},
            revision,
        )

    async def _change(
        self,
        user_id: int,
        action: str,
        details: dict[str, Any],
        revision: int,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """Сериализует проверку версии, ход и запись идемпотентного ответа."""
        _check_user(user_id)
        _check_revision(revision)
        _check_position(details["day"], details["index"])
        identifier = _request_uuid(request_id) if request_id is not None else None
        if action != "draft" and identifier is None:
            raise GameError("invalid_request_id", "Не задан ID запроса.")
        fingerprint = hashlib.sha256(
            json.dumps(
                {"action": action, "revision": revision, **details},
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
                allow_nan=False,
            ).encode("utf-8")
        ).hexdigest()
        async with self._serialized(user_id):
            async with self._sessions.begin() as session:
                now = self._clock_now()
                profile = await self._profile(session, user_id, now)
                row = await self._settings_row(session, user_id)
                current, expires = _game_period(
                    now, _stored_zone(row["data"]), profile["history"]
                )
                if identifier is not None:
                    query = select(requests_table).where(
                        requests_table.c.user_id == user_id,
                        requests_table.c.request_id == identifier,
                    )
                    previous = (await session.execute(query)).mappings().one_or_none()
                    if previous is not None:
                        if previous["fingerprint"] != fingerprint:
                            raise GameError(
                                "request_id_conflict",
                                "ID запроса уже использован для другого хода.",
                                409,
                            )
                        response = previous["response"]
                        if response["day"] != current.isoformat():
                            raise GameError(
                                "day_changed",
                                "Игровой день сменился. Открыто новое слово.",
                                409,
                            )
                        if response["game"]["index"] != 0:
                            raise GameError(
                                "game_changed", "Открыто слово текущего дня.", 409
                            )
                        return response | {"expires_at": _timestamp(expires)}
                if profile["revision"] != revision:
                    raise _version_conflict()
                if action == "guess":
                    state = self._rules.submit(
                        profile["history"],
                        details["day"],
                        details["guess"],
                        today=current,
                        index=details["index"],
                        player_id=user_id,
                    )
                else:
                    state = self._draft_state(
                        profile["history"], details, current, user_id
                    )
                new_revision = await self._save(session, profile, state["history"])
                response = _public_state(state, new_revision, expires)
                if identifier is not None:
                    await session.execute(
                        requests_table.insert().values(
                            user_id=user_id,
                            request_id=identifier,
                            fingerprint=fingerprint,
                            response=response,
                        )
                    )
                return response

    def _draft_state(
        self,
        history: list,
        details: dict[str, Any],
        today: date,
        player_id: int = 0,
    ) -> dict[str, Any]:
        """Меняет только черновик активной партии, не принимая ходы клиента."""
        state = self._rules.bootstrap(history, today=today, player_id=player_id)
        if state["game"]["status"] == "exhausted":
            raise GameError("no_more_words", "Все доступные слова уже сыграны.", 409)
        if details["day"] != state["day"]:
            raise GameError(
                "day_changed",
                "Игровой день сменился. Открыто новое слово.",
                409,
            )
        if details["index"] != state["game"]["index"]:
            raise GameError(
                "game_changed",
                "Партия изменилась. Загрузите актуальное поле.",
                409,
            )
        if state["game"]["outcome"] is not None and details["draft"]:
            raise GameError("game_finished", "Эта партия уже завершена.", 409)
        for record in state["history"]:
            if record["day"] == details["day"] and record["index"] == details["index"]:
                record["draft"] = details["draft"]
                break
        return self._rules.bootstrap(state["history"], today=today, player_id=player_id)

    async def _settings_row(self, session: AsyncSession, user_id: int) -> RowMapping:
        """Блокирует настройки и создаёт безопасные значения по умолчанию."""
        query = (
            select(settings_table)
            .where(settings_table.c.user_id == user_id)
            .with_for_update()
        )
        row = (await session.execute(query)).mappings().one_or_none()
        if row is None:
            insert = pg_insert if self._dialect == "postgresql" else sqlite_insert
            await session.execute(
                insert(settings_table)
                .values(
                    user_id=user_id,
                    data={
                        "name": "Игрок",
                        "timezone": DEFAULT_TIMEZONE,
                        "reminder_enabled": False,
                    },
                )
                .on_conflict_do_nothing(index_elements=[settings_table.c.user_id])
            )
            row = (await session.execute(query)).mappings().one()
        return row

    async def settings(
        self,
        user_id: int,
        *,
        display_name: str | None = None,
        timezone_name: str | None = None,
        reminder_enabled: bool | None = None,
    ) -> dict[str, Any]:
        """Читает предпочтения и обновляет только явно переданные значения."""
        _check_user(user_id)
        if timezone_name is not None:
            timezone_name = validate_timezone(timezone_name)
        if reminder_enabled is not None and type(reminder_enabled) is not bool:
            raise GameError("invalid_settings", "Некорректная настройка напоминания.")
        async with self._serialized(user_id):
            async with self._sessions.begin() as session:
                await self._profile(session, user_id, self._clock_now())
                row = await self._settings_row(session, user_id)
                data = dict(row["data"])
                if display_name is not None:
                    data["name"] = _display_name(display_name)
                if timezone_name is not None:
                    data["timezone"] = timezone_name
                if reminder_enabled is not None:
                    data["reminder_enabled"] = reminder_enabled
                if data != row["data"]:
                    await session.execute(
                        update(settings_table)
                        .where(settings_table.c.user_id == user_id)
                        .values(data=data)
                    )
                return _settings_public(data)

    async def leaderboard(self, user_id: int) -> dict[str, Any]:
        """Считает открытый рейтинг без выдачи личной истории и новых слов."""
        _check_user(user_id)
        async with self._sessions() as session:
            profiles = (
                (
                    await session.execute(
                        select(
                            profiles_table.c.user_id,
                            profiles_table.c.history,
                            profiles_table.c.dictionary_id,
                            settings_table.c.data,
                        ).select_from(
                            profiles_table.outerjoin(
                                settings_table,
                                settings_table.c.user_id == profiles_table.c.user_id,
                            )
                        )
                    )
                )
                .mappings()
                .all()
            )
        now = self._clock_now()
        participants = []
        for profile in profiles:
            try:
                history = profile["history"]
                data = profile["data"] if isinstance(profile["data"], dict) else {}
                today, _ = _game_period(now, _stored_zone(data), history)
                if profile["dictionary_id"] != self._rules.dictionary_id:
                    history = self._rules.migrate_history(
                        history, profile["dictionary_id"], today
                    )
                stats = self._rules.statistics(history, today=today)
            except GameError:
                # Повреждённый профиль не меняем и не включаем в публичную доску.
                continue
            if stats["played"] < MIN_RATED_GAMES or stats["score"] is None:
                continue
            participants.append(
                {
                    "user_id": profile["user_id"],
                    "name": _display_name(data.get("name", "Игрок")),
                    "played": stats["played"],
                    "score": stats["score"],
                    "is_self": profile["user_id"] == user_id,
                }
            )
        participants.sort(
            key=lambda item: (-item["score"], -item["played"], item["user_id"])
        )
        rank = 0
        previous = None
        self_position = None
        for position, participant in enumerate(participants):
            pair = (participant["score"], participant["played"])
            if pair != previous:
                rank += 1
                previous = pair
            participant["rank"] = rank
            if participant["is_self"]:
                self_position = position
        separator = None
        selected = participants[:10]
        if len(participants) > 10 and self_position is not None and self_position >= 10:
            if len(participants) - self_position - 1 < 2:
                start = self_position - 4
            else:
                start = self_position - 2
            selected = participants[:5] + participants[start : start + 5]
            separator = 5
        return {
            "rows": [
                {key: value for key, value in row.items() if key != "user_id"}
                for row in selected
            ],
            "separator_after": separator,
            "total": len(participants),
            "self_eligible": self_position is not None,
        }

    async def claim_due_reminders(
        self,
        now: datetime,
        limit: int = 100,
        *,
        allowed_user_ids: set[int] | None = None,
    ) -> list[dict[str, Any]]:
        """Сохраняет новое слово до выдачи заявки на отправку напоминания."""
        if not isinstance(now, datetime) or now.utcoffset() is None:
            raise ValueError("Нужны часы с часовым поясом")
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("Лимит отправок должен быть от 1 до 1000")
        if allowed_user_ids is not None:
            for user_id in allowed_user_ids:
                _check_user(user_id)
            if not allowed_user_ids:
                return []
        now = now.astimezone(timezone.utc)
        query = (
            select(settings_table.c.user_id)
            .where(settings_table.c.data["reminder_enabled"].as_boolean().is_(True))
            .order_by(settings_table.c.user_id)
        )
        if allowed_user_ids is not None:
            query = query.where(settings_table.c.user_id.in_(allowed_user_ids))
        async with self._sessions() as session:
            user_ids = (await session.scalars(query)).all()
        deliveries = []
        for user_id in user_ids:
            if len(deliveries) >= limit:
                break
            async with self._serialized(user_id):
                async with self._sessions.begin() as session:
                    profile = (
                        (
                            await session.execute(
                                select(profiles_table)
                                .where(profiles_table.c.user_id == user_id)
                                .with_for_update()
                            )
                        )
                        .mappings()
                        .one_or_none()
                    )
                    if profile is None:
                        continue
                    row = await self._settings_row(session, user_id)
                    original = row["data"]
                    data = dict(original)
                    if data.get("reminder_enabled") is not True:
                        continue
                    zone = _stored_zone(data)
                    local_day = now.astimezone(zone).date()
                    start = _day_start(local_day, zone)
                    if not start <= now <= start + REMINDER_GRACE:
                        continue
                    day = local_day.isoformat()
                    same_schedule = (
                        data.get("reminder_day") == day
                        and data.get("reminder_timezone") == zone.key
                    )
                    claimed_day = data.get("reminder_claimed_day")
                    if not isinstance(claimed_day, str):
                        claimed_day = ""
                    retry = same_schedule and data.get("reminder_status") == "retry"
                    if (
                        claimed_day > day
                        or (claimed_day == day and not retry)
                        or (same_schedule and data.get("reminder_status") == "skipped")
                    ):
                        continue
                    due = (
                        max(start, datetime.fromisoformat(data["reminder_due_at"]))
                        if retry
                        else start
                    )
                    if now < due:
                        continue
                    data.update(
                        reminder_day=day,
                        reminder_timezone=zone.key,
                        reminder_due_at=due.isoformat(),
                        reminder_attempts=(
                            data.get("reminder_attempts", 0) if retry else 0
                        ),
                    )
                    daily = None
                    try:
                        current, _ = _game_period(now, zone, profile["history"])
                        if current == local_day:
                            if profile["dictionary_id"] != self._rules.dictionary_id:
                                profile = await self._profile(session, user_id, now)
                            state = self._rules.bootstrap(
                                profile["history"], today=current, player_id=user_id
                            )
                            daily = next(
                                (
                                    record
                                    for record in state["history"]
                                    if record["day"] == day and record["index"] == 0
                                ),
                                None,
                            )
                            await self._save(session, profile, state["history"])
                    except GameError:
                        daily = None
                    if (
                        daily is None
                        or daily["answer"] in daily["guesses"]
                        or len(daily["guesses"]) >= MAX_ATTEMPTS
                    ):
                        data["reminder_status"] = "skipped"
                    else:
                        token = str(uuid4())
                        data.update(
                            reminder_status="claimed",
                            reminder_claimed_day=day,
                            reminder_claim_token=token,
                            reminder_attempts=data["reminder_attempts"] + 1,
                        )
                        deliveries.append({"user_id": user_id, "claim_token": token})
                    if data != original:
                        await session.execute(
                            update(settings_table)
                            .where(settings_table.c.user_id == user_id)
                            .values(data=data)
                        )
        return deliveries

    async def finish_reminder(
        self,
        user_id: int,
        claim_token: str,
        outcome: str,
        retry_at: datetime | None = None,
    ) -> None:
        """Подтверждает отправку или разрешает ограниченный явный повтор."""
        _check_user(user_id)
        if outcome not in {"sent", "blocked", "retry", "failed"}:
            raise ValueError("Неизвестный исход отправки")
        if retry_at is not None and (
            not isinstance(retry_at, datetime) or retry_at.utcoffset() is None
        ):
            raise ValueError("Повтор требует времени с часовым поясом")
        async with self._serialized(user_id):
            async with self._sessions.begin() as session:
                row = (
                    (
                        await session.execute(
                            select(settings_table)
                            .where(settings_table.c.user_id == user_id)
                            .with_for_update()
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
                if row is None:
                    return
                data = dict(row["data"])
                if (
                    data.get("reminder_claim_token") != claim_token
                    or data.get("reminder_status") != "claimed"
                ):
                    return
                if outcome == "blocked":
                    data["reminder_enabled"] = False
                if outcome == "retry":
                    allowed = (
                        retry_at is not None
                        and data.get("reminder_attempts", 0) < MAX_REMINDER_ATTEMPTS
                    )
                    if allowed:
                        start = _day_start(
                            date.fromisoformat(data["reminder_day"]),
                            ZoneInfo(data["reminder_timezone"]),
                        )
                        allowed = start <= retry_at <= start + REMINDER_GRACE
                    if allowed:
                        data["reminder_due_at"] = retry_at.astimezone(
                            timezone.utc
                        ).isoformat()
                    else:
                        outcome = "failed"
                data["reminder_status"] = outcome
                await session.execute(
                    update(settings_table)
                    .where(settings_table.c.user_id == user_id)
                    .values(data=data)
                )
