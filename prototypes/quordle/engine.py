"""Правила КВОРДЛИ: четыре поля, общие ходы и календарь ответов."""

from __future__ import annotations

import json
import random
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any

from prototypes.wordli.daily_calendar import BOARD_COUNT, CALENDAR_START, daily_boards
from prototypes.wordli.engine import (
    DEFAULT_DICTIONARY,
    STATE_PRIORITY,
    GameError,
    evaluate_guess,
    normalize_draft,
    normalize_word,
    rating_summary,
)

MAX_ATTEMPTS = 9
Profile = dict[str, Any]
Record = dict[str, Any]


def _today(value: date | None) -> date:
    """Возвращает игровую дату UTC."""
    day = datetime.now(timezone.utc).date() if value is None else value
    if type(day) is not date or day == date.max:
        raise GameError("invalid_day", "Некорректная игровая дата.")
    return day


def _found(record: Record) -> dict[str, int]:
    """Находит номер первого успешного хода для каждого ответа."""
    found: dict[str, int] = {}
    for move, guess in enumerate(record["guesses"], 1):
        if guess in record["answers"]:
            found.setdefault(guess, move)
    return found


def _status(record: Record, solved: int, day: date) -> str:
    """Определяет исход, не превращая просрочку в поражение."""
    if solved == BOARD_COUNT:
        return "won"
    if len(record["guesses"]) == MAX_ATTEMPTS:
        return "lost"
    return "expired" if record["day"] < day.isoformat() else "in_progress"


def _answer_revealed(status: str, solved: bool) -> bool:
    """Проверяет, раскрыт ли ответ этого поля в публичном состоянии."""
    return solved or status in {"won", "lost"}


def _points(status: str, solved: int, attempts: int) -> int | None:
    """Начисляет по пять за слово и за сэкономленный при победе ход."""
    if status == "won":
        return 5 * (solved + MAX_ATTEMPTS - attempts)
    return 5 * solved if status == "lost" else None


class QuordleEngine:
    """Обрабатывает переданный профиль; сам не хранит игровые сессии."""

    def __init__(
        self,
        dictionary_path: Path | None = None,
        rng: random.Random | None = None,
    ) -> None:
        """Загружает общий с 5БУКВ фиксированный словарь."""
        path = dictionary_path or DEFAULT_DICTIONARY
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        self.dictionary_id: str = data["dictionary_id"]
        self._words = frozenset(data["words"])
        self._answers = tuple(data["answers"])
        if (
            len(set(self._answers)) != len(self._answers)
            or len(self._answers) < BOARD_COUNT
            or not self._words.issuperset(self._answers)
        ):
            raise ValueError("Некорректный набор ответов КВОРДЛИ")
        self._rng = rng if rng is not None else random.SystemRandom()

    def _personal_draw(self, profile: Profile) -> list[str]:
        """Выдаёт слова из личной колоды только до перехода на календарь."""
        if (
            profile["dictionary_id"] != self.dictionary_id
            or len(profile["deck"]) < BOARD_COUNT
        ):
            deck = list(self._answers)
            self._rng.shuffle(deck)
            profile.update(
                deck=deck, cycle=profile["cycle"] + 1,
                dictionary_id=self.dictionary_id,
            )
        deck = profile["deck"]
        answers = deck[-BOARD_COUNT:]
        del deck[-BOARD_COUNT:]
        return answers

    def _deal(self, profile: Profile, day: date, index: int) -> None:
        """Закрепляет новые ответы, не затрагивая уже выданные партии."""
        if not profile:
            profile.update(history=[], deck=[], cycle=0, dictionary_id=None)
        if day >= CALENDAR_START:
            cycle, answers = daily_boards(self._answers, day)
            profile.update(deck=[], cycle=cycle, dictionary_id=self.dictionary_id)
        else:
            answers = self._personal_draw(profile)
        profile["history"].append({
            "day": day.isoformat(),
            "index": index,
            "cycle": profile["cycle"],
            "dictionary_id": self.dictionary_id,
            "answers": answers,
            "guesses": [],
            "draft": "",
        })

    @staticmethod
    def _daily(profile: Profile, day: date) -> Record | None:
        """Выбирает первую партию дня, не удаляя старые дополнительные партии."""
        target = day.isoformat()
        for record in reversed(profile.get("history", [])):
            if record["day"] < target:
                break
            if record["day"] == target and record["index"] == 0:
                return record
        return None

    @staticmethod
    def _current(profile: Profile, day: date) -> Record:
        """Отклоняет устаревшее действие, не расходуя ход новой игры."""
        history = profile.get("history")
        record = QuordleEngine._daily(profile, day)
        if record is None or history[-1]["day"] != day.isoformat():
            raise GameError("day_changed", "Откройте актуальную партию.", 409)
        return record

    def _active(self, profile: Profile, day: date) -> Record:
        """Возвращает текущую незавершённую партию для ввода."""
        record = self._current(profile, day)
        if _status(record, len(_found(record)), day) != "in_progress":
            raise GameError("game_finished", "Эта партия уже завершена.", 409)
        return record

    def bootstrap(self, profile: Profile, today: date | None = None) -> dict:
        """Восстанавливает единственную партию дня или выдаёт новую четвёрку."""
        day = _today(today)
        history = profile.get("history", [])
        if history and history[-1]["day"] > day.isoformat():
            raise GameError(
                "invalid_day", "Дата партии опережает серверную.", 409
            )
        if not history or history[-1]["day"] != day.isoformat():
            self._deal(profile, day, 0)
        return self.public_state(profile, day)

    def submit(
        self, profile: Profile, word: str, today: date | None = None,
    ) -> dict:
        """Проверяет одну общую попытку сразу на всех открытых полях."""
        day = _today(today)
        record = self._active(profile, day)
        guess = normalize_word(word)
        if guess not in self._words and guess not in record["answers"]:
            raise GameError("unknown_word", "Такого слова нет в словаре.")
        record["guesses"].append(guess)
        record["draft"] = ""
        return self.public_state(profile, day)

    def set_draft(
        self, profile: Profile, draft: str, today: date | None = None,
    ) -> dict:
        """Сохраняет общий черновик с позициями введённых букв."""
        day = _today(today)
        record = self._active(profile, day)
        record["draft"] = normalize_draft(draft)
        return self.public_state(profile, day)

    def next_game(self, profile: Profile, today: date | None = None) -> dict:
        """Отклоняет запрос старого клиента на дополнительную партию."""
        raise GameError("daily_limit", "На сегодня доступна одна партия.", 409)

    @staticmethod
    def first_game_completed(profile: Profile, day: date) -> bool:
        """Сообщает, окончена ли первая партия указанных игровых суток."""
        target = _today(day)
        record = QuordleEngine._daily(profile, target)
        return record is not None and _status(record, len(_found(record)), target) in {
            "won", "lost",
        }

    def can_define(
        self, profile: Profile, word: str, today: date | None = None,
    ) -> bool:
        """Разрешает определения раскрытых ответов только на текущем итоге."""
        value = normalize_word(word)
        day = _today(today)
        try:
            record = self._current(profile, day)
        except GameError:
            return False
        found = _found(record)
        status = _status(record, len(found), day)
        return (
            status in {"won", "lost"}
            and value in record["answers"]
            and _answer_revealed(status, value in found)
        )

    def stats(
        self,
        profile: Profile,
        today: date | None = None,
        *,
        include_rating_details: bool = False,
    ) -> dict[str, Any]:
        """Считает статистику всех циклов, не оценивая просроченные партии."""
        day = _today(today)
        played = wins = streak = maximum = winning_attempts = 0
        solved_words = expired_solved_words = 0
        results = []
        distribution = [0] * (MAX_ATTEMPTS - BOARD_COUNT + 1)
        for record in profile.get("history", []):
            solved = len(_found(record))
            solved_words += solved
            attempts = len(record["guesses"])
            status = _status(record, solved, day)
            if status == "expired":
                expired_solved_words += solved
            result = _points(status, solved, attempts)
            if result is None:
                continue
            won = status == "won"
            results.append((date.fromisoformat(record["day"]), won, result, attempts))
            played += 1
            if won:
                wins += 1
                streak += 1
                maximum = max(maximum, streak)
                winning_attempts += attempts
                distribution[attempts - BOARD_COUNT] += 1
            else:
                streak = 0
        return {
            "played": played, "wins": wins, "solved_words": solved_words,
            "expired_solved_words": expired_solved_words,
            "win_rate": wins * 100 / played if played else 0.0,
            "win_streak": streak, "max_streak": maximum,
            "average": winning_attempts / wins if wins else None,
            "distribution": distribution,
            **rating_summary(results, day, include_details=include_rating_details),
        }

    def public_state(self, profile: Profile, today: date | None = None) -> dict:
        """Готовит представление без колоды и скрытых ответов."""
        day = _today(today)
        if not profile.get("history"):
            raise GameError("no_game", "Сначала откройте игру.", 409)
        record = self._daily(profile, day) or profile["history"][-1]
        guesses = record["guesses"]
        found = _found(record)
        status = _status(record, len(found), day)
        boards = []
        for answer in record["answers"]:
            solved_at = found.get(answer)
            rows = []
            keyboard: dict[str, str] = {}
            for guess in guesses[:solved_at]:
                states = evaluate_guess(answer, guess)
                rows.append({"word": guess, "states": states})
                for letter, state in zip(guess, states):
                    if STATE_PRIORITY[state] > STATE_PRIORITY.get(
                        keyboard.get(letter, ""), 0
                    ):
                        keyboard[letter] = state
            revealed = _answer_revealed(status, solved_at is not None)
            boards.append({
                "solved": solved_at is not None, "solved_at": solved_at,
                "rows": rows, "keyboard": keyboard,
                "answer": answer if revealed else None,
            })
        expires = datetime.combine(day + timedelta(days=1), time(), timezone.utc)
        return {
            "day": day.isoformat(),
            "expires_at": expires.isoformat().replace("+00:00", "Z"),
            "dictionary": {
                "id": self.dictionary_id, "size": len(self._words),
                "answers": len(self._answers),
            },
            "game": {
                "id": f"{record['day']}:{record['index']}",
                "day": record["day"],
                "cycle": record["cycle"],
                "dictionary_id": record["dictionary_id"],
                "status": status, "draft": record["draft"],
                "attempts": len(guesses), "solved": len(found),
                "result_score": _points(status, len(found), len(guesses)),
                "boards": boards,
            },
            "stats": self.stats(profile, day),
        }
