"""Автономные проверки правил КВОРДЛИ без БД и Telegram."""

import json
import random
import unittest
from copy import deepcopy
from datetime import date, timedelta
from unittest.mock import patch

from prototypes.quordle.engine import GameError, QuordleEngine
from prototypes.wordli.daily_calendar import CALENDAR_START, daily_boards, daily_word
from prototypes.wordli.engine import LocalGameEngine


class QuordleEngineTest(unittest.TestCase):
    """Проверяет общий календарь, раздельные ходы и оценку партий."""

    def setUp(self) -> None:
        """Готовит словарь с неполным остатком в два ответа."""
        self.answers = [
            "МАСКА", "КАССА", "СОСНА", "НАСОС", "КОШКА",
            "ЛОЖКА", "БУЛКА", "КОФТА", "МЕТРО", "НОРКА",
        ]
        payload = {
            "dictionary_id": "test-quordle",
            "words": self.answers + ["АРГОН", "АКТЕР"],
            "answers": self.answers,
        }
        with patch("pathlib.Path.read_text", return_value=json.dumps(payload)):
            self.engine = QuordleEngine(rng=random.Random(2))
        self.day = date(2026, 11, 21)
        self.profile = {}
        self.engine.bootstrap(self.profile, self.day)

    @property
    def answers_now(self) -> list[str]:
        """Возвращает четыре зафиксированных ответа тестовой партии."""
        return self.profile["history"][-1]["answers"]

    def move(self, word: str) -> dict:
        """Отправляет допустимое слово от текущего игрока."""
        return self.engine.submit(self.profile, word, self.day)

    def next_day(self) -> dict:
        """Открывает игру на следующий день без дополнительной партии."""
        self.day += timedelta(days=1)
        return self.engine.bootstrap(self.profile, self.day)

    def solve(self, attempts: int = 4) -> dict:
        """Завершает партию за указанное число ходов."""
        for _ in range(attempts - 4):
            self.move("АРГОН")
        for answer in self.answers_now:
            state = self.move(answer)
        return state

    def test_bootstrap_persists_private_draw_without_revealing_it(self) -> None:
        """Повторное открытие не меняет профиль и не выдаёт ответы."""
        before = deepcopy(self.profile)
        view = self.engine.bootstrap(self.profile, self.day)
        self.assertEqual(before, self.profile)
        self.assertEqual(view["expires_at"], "2026-11-22T00:00:00Z")
        self.assertEqual(len(set(self.answers_now)), 4)
        self.assertEqual(view["game"]["status"], "in_progress")
        self.assertIsNone(view["game"]["result_score"])
        self.assertEqual(view["game"]["attempts"], 0)
        self.assertNotIn("history", view)
        self.assertNotIn("deck", view)
        self.assertTrue(all(b["answer"] is None for b in view["game"]["boards"]))

    def test_unknown_draft_and_repeat(self) -> None:
        """Ошибки сохраняют черновик, а повтор принятого слова тратит ход."""
        state = self.engine.set_draft(self.profile, " а ё ", self.day)
        self.assertEqual(state["game"]["draft"], " А Е")
        before = deepcopy(self.profile)
        for bad in ["ААААА", "А", "ABCDE"]:
            with self.assertRaises(GameError):
                self.move(bad)
        with self.assertRaises(GameError):
            self.engine.set_draft(self.profile, "123", self.day)
        with self.assertRaises(GameError) as rejected:
            self.engine.next_game(self.profile, self.day)
        self.assertEqual((rejected.exception.code, rejected.exception.status),
                         ("daily_limit", 409))
        self.assertEqual(self.profile, before)
        self.move("актёр")
        state = self.move("АКТЕР")
        self.assertEqual(state["game"]["attempts"], 2)
        self.assertEqual(state["game"]["draft"], "")
        self.assertEqual(state["game"]["boards"][0]["rows"][0]["word"], "АКТЕР")

    def test_per_board_presence_and_frozen_keyboard(self) -> None:
        """Каждое поле оценивает повторы независимо и замирает при решении."""
        self.profile["history"][-1]["answers"] = self.answers[:4]
        first = self.move("КАССА")
        board = first["game"]["boards"][0]
        self.assertEqual(
            board["rows"][0]["states"],
            ["present", "correct", "correct", "absent", "correct"],
        )
        self.assertEqual(board["keyboard"]["С"], "correct")
        frozen = first["game"]["boards"][1]
        self.assertEqual(frozen["solved_at"], 1)
        self.assertEqual(frozen["answer"], "КАССА")
        next_view = self.move("АРГОН")
        self.assertEqual(frozen, next_view["game"]["boards"][1])
        self.assertEqual(len(next_view["game"]["boards"][0]["rows"]), 2)

    def test_wordli_feedback_on_four_boards_after_reload(self) -> None:
        """Все поля используют правила 5БУКВ при ходе и после перезагрузки."""
        answers = ["КРОНА", "КОФТА", "МЕТРО", "БУЛКА"]
        guesses = ["ПАРОМ", "СОПЛО"]
        quordle = QuordleEngine()
        profile: dict = {}
        quordle.bootstrap(profile, self.day)
        profile["history"][0]["answers"] = answers
        for word in guesses:
            state = quordle.submit(profile, word, self.day)
        boards = state["game"]["boards"]
        duplicate_marks = [
            (b["rows"][1]["states"][1], b["rows"][1]["states"][4]) for b in boards
        ]
        self.assertEqual(duplicate_marks, [
            ("present", "absent"), ("correct", "absent"),
            ("absent", "correct"), ("absent", "absent"),
        ])
        self.assertEqual(
            [board["keyboard"]["О"] for board in boards],
            ["present", "correct", "correct", "absent"],
        )
        wordli = LocalGameEngine()
        for answer, board in zip(answers, boards):
            record = {
                "day": self.day.isoformat(), "index": 0,
                "answer": answer, "dictionary_id": wordli.dictionary_id,
                "guesses": guesses, "draft": "",
            }
            single = wordli.bootstrap([record], self.day)["game"]
            self.assertEqual(board["rows"], single["rows"])
            self.assertEqual(board["keyboard"], single["keyboard"])
        restored = quordle.bootstrap(json.loads(json.dumps(profile)), self.day)
        self.assertEqual(restored, state)

    def test_repeated_e_on_four_boards(self) -> None:
        """Распределяет две Е в ПЕНИЕ и сохраняет лучший цвет каждой клавиши."""
        engine = QuordleEngine()
        profile: dict = {}
        engine.bootstrap(profile, self.day)
        profile["history"][0]["answers"] = ["МЕШОК", "ШОССЕ", "БИЛЕТ", "ВЕТЕР"]
        boards = engine.submit(profile, "ПЕНИЕ", self.day)["game"]["boards"]
        expected = [
            ("correct", "absent", "correct"),
            ("absent", "correct", "correct"),
            ("present", "absent", "present"),
            ("correct", "present", "correct"),
        ]
        self.assertEqual(len(boards), len(expected))
        for board, marks in zip(boards, expected):
            row = board["rows"][0]["states"]
            self.assertEqual((row[1], row[4], board["keyboard"]["Е"]), marks)

    def test_partial_loss_and_definition_rights(self) -> None:
        """После поражения все раскрытые ответы кликабельны до новой игры."""
        answers = list(self.answers_now)
        for answer in answers[:3]:
            self.move(answer)
        for _ in range(6):
            view = self.move("АРГОН")
        game = view["game"]
        self.assertEqual((game["status"], game["result_score"]), ("lost", 15))
        self.assertEqual([b["answer"] for b in game["boards"]], answers)
        for answer in answers:
            self.assertTrue(self.engine.can_define(self.profile, answer, self.day))
        self.assertFalse(self.engine.can_define(self.profile, "АРГОН", self.day))
        stats = view["stats"]
        self.assertEqual((stats["played"], stats["solved_words"]), (1, 3))
        self.assertEqual((stats["wins"], stats["average"]), (0, None))
        with self.assertRaises(GameError):
            self.move(answers[3])
        before = deepcopy(self.profile)
        for _ in range(2):
            with self.assertRaises(GameError) as rejected:
                self.engine.next_game(self.profile, self.day)
            self.assertEqual(rejected.exception.code, "daily_limit")
        self.assertEqual(self.profile, before)
        self.assertEqual(self.engine.bootstrap(self.profile, self.day), view)
        self.next_day()
        for answer in answers:
            self.assertFalse(self.engine.can_define(self.profile, answer, self.day))

    def test_definitions_open_on_win_not_on_active_board(self) -> None:
        """Даже закрытое поле не открывает справочник посреди игры."""
        answers = list(self.answers_now)
        game = self.move(answers[0])["game"]
        self.assertEqual(game["boards"][0]["answer"], answers[0])
        for answer in answers:
            self.assertFalse(self.engine.can_define(self.profile, answer, self.day))
        for answer in answers[1:]:
            game = self.move(answer)["game"]
        self.assertEqual(game["status"], "won")
        for board in game["boards"]:
            self.assertTrue(
                self.engine.can_define(self.profile, board["answer"], self.day)
            )
        self.assertFalse(self.engine.can_define(self.profile, "АРГОН", self.day))

    def test_real_dictionary_and_independent_players(self) -> None:
        """Игроки получают одинаковые поля, но независимые ходы и историю."""
        engine = QuordleEngine(rng=random.Random(9))
        first: dict = {}
        second: dict = {}
        day = CALENDAR_START
        start = engine.bootstrap(first, day)
        other = engine.bootstrap(second, day)
        self.assertGreaterEqual(start["dictionary"]["answers"], 4)
        self.assertEqual(start["dictionary"], other["dictionary"])
        self.assertEqual(
            first["history"][0]["answers"], second["history"][0]["answers"]
        )
        answers = first["history"][0]["answers"]
        for answer in answers[:2]:
            engine.submit(first, answer, day)
        for _ in range(7):
            view = engine.submit(first, answers[0], day)
        self.assertEqual(view["game"]["result_score"], 10)
        self.assertEqual(engine.public_state(second, day), other)

    def test_shared_calendar_across_cycles(self) -> None:
        """Циклы не пересекаются в один день и не зависят от порядка слов."""
        real = QuordleEngine()._answers
        for words in (real, real[:8], real[:5]):
            days = len(words) // 4
            reversed_words = tuple(reversed(words))
            seen: set[str] = set()
            for offset in range(2 * len(words)):
                day = CALENDAR_START + timedelta(days=offset)
                cycle, boards = daily_boards(words, day)
                self.assertEqual(cycle, offset // days + 1)
                if offset % days == 0:
                    seen.clear()
                self.assertEqual(len(set(boards)), 4)
                self.assertTrue(seen.isdisjoint(boards))
                seen.update(boards)
                self.assertNotIn(daily_word(reversed_words, day), boards)
                self.assertEqual(daily_boards(reversed_words, day), (cycle, boards))

    def test_transition_preserves_game_and_skips_missed_days(self) -> None:
        """Старые ходы остаются личными, пропуск не сдвигает календарь."""
        self.day = CALENDAR_START - timedelta(days=1)
        self.engine.bootstrap(self.profile, self.day)
        self.solve()
        self.next_day()
        # Уже выданная четвёрка на дату перехода отличается от общей.
        self.answers_now.reverse()
        self.move(self.answers_now[0])
        self.engine.set_draft(self.profile, "КО", self.day)
        saved = deepcopy(self.profile)
        self.engine.bootstrap(self.profile, self.day)
        self.assertEqual(self.profile, saved)

        later = self.day + timedelta(days=5)
        stats = self.engine.stats(self.profile, later)
        state = self.engine.bootstrap(self.profile, later)
        newcomer: dict = {}
        self.engine.bootstrap(newcomer, later)
        self.assertEqual(self.profile["history"][:-1], saved["history"])
        self.assertEqual(self.profile["history"][-1], newcomer["history"][0])
        self.assertEqual(state["stats"], stats)
        self.assertEqual(state["stats"]["wins"], 1)

    def test_rating_distribution_and_delta(self) -> None:
        """Проверяет начисление с первой победы и дальнейший прирост."""
        results = (
            (45, 50, None), (40, 95, 45), (35, 135, 40),
            (30, 170, 35), (25, 200, 30), (20, 225, 25),
        )
        for number, (points, score, delta) in enumerate(results, start=1):
            if number > 1:
                self.next_day()
            view = self.solve(attempts=number + 3)
            self.assertEqual(view["game"]["result_score"], points)
            self.assertEqual(view["stats"]["score"], score)
            self.assertEqual(view["stats"]["score_delta"], delta)
        stats = view["stats"]
        self.assertEqual(stats["distribution"], [1] * 6)
        self.assertEqual((stats["win_streak"], stats["max_streak"]), (6, 6))
        self.assertEqual(stats["average"], 6.5)
        self.next_day()
        self.move(self.answers_now[0])
        for _ in range(8):
            view = self.move("АРГОН")
        self.assertEqual(view["game"]["result_score"], 5)
        self.assertEqual(view["stats"]["score"], 230)
        self.assertEqual(view["stats"]["score_delta"], 5)
        self.assertEqual(view["stats"]["win_streak"], 0)
        self.next_day()
        for _ in range(9):
            view = self.move("АРГОН")
        self.assertEqual(view["game"]["result_score"], 0)
        self.assertEqual(view["stats"]["score"], 230)
        self.assertIsNone(view["stats"]["score_delta"])
        self.assertEqual(view["game"]["solved"], 0)
        for board in view["game"]["boards"]:
            self.assertTrue(
                self.engine.can_define(self.profile, board["answer"], self.day)
            )

    def test_rating_caps_games_and_bonus_not_lifetime_stats(self) -> None:
        """Тридцать идеальных побед дают 1400, следующая заменяет первую."""
        for number in range(30):
            if number:
                self.next_day()
            stats = self.solve()["stats"]
        self.assertEqual(stats["score"], 1400)
        self.assertEqual(stats["score_delta"], 45)
        self.assertEqual(stats["rating_played"], 30)

        self.next_day()
        stats = self.solve(attempts=9)["stats"]
        self.assertEqual(stats["score"], 1375)
        self.assertEqual(stats["score_delta"], -25)
        self.assertEqual(stats["rating_played"], 30)
        self.assertEqual((stats["played"], stats["max_streak"]), (31, 31))

    def test_rating_expires_without_new_moves(self) -> None:
        """Пропуск не рвёт серию, а выбывание игр не меняет дельту партии."""
        first = self.day
        self.solve()
        self.next_day()
        self.move(self.answers_now[0])
        self.next_day()
        self.solve(attempts=9)
        before = deepcopy(self.profile)
        for age, played, score, delta in (
            (39, 2, 75, 25),
            (40, 1, 25, 25),
            (42, 0, None, None),
        ):
            with self.subTest(age=age):
                today = first + timedelta(days=age)
                stats = self.engine.stats(self.profile, today)
                self.assertEqual(stats["rating_played"], played)
                self.assertEqual(stats["score"], score)
                self.assertEqual(stats["score_delta"], delta)
                self.assertEqual((stats["played"], stats["wins"]), (2, 2))
                self.assertEqual(stats["max_streak"], 2)
        self.assertEqual(self.profile, before)

    def test_rating_counts_losses_after_first_win(self) -> None:
        """Включает очки проигрышей только после первой победы."""
        for number in range(5):
            if number:
                self.next_day()
            self.move(self.answers_now[0])
            for _ in range(8):
                view = self.move("АРГОН")
            self.assertEqual(view["game"]["result_score"], 5)
            self.assertIsNone(view["stats"]["score"])
            self.assertIsNone(view["stats"]["score_delta"])
        self.next_day()
        view = self.solve(attempts=9)
        self.assertEqual(view["stats"]["played"], 6)
        self.assertEqual(view["stats"]["wins"], 1)
        self.assertEqual(view["stats"]["score"], 50)  # 5 × 5 + 20 + 5
        self.assertIsNone(view["stats"]["score_delta"])

    def test_cycle_and_expiry_keep_word_progress(self) -> None:
        """Просрочка не проигрыш; новый полный цикл не обнуляет историю."""
        first = set(self.answers_now)
        solved = self.answers_now[0]
        self.move(solved)
        tomorrow = self.day + timedelta(days=1)
        before = deepcopy(self.profile)
        with self.assertRaises(GameError) as stale:
            self.engine.submit(self.profile, "АРГОН", tomorrow)
        self.assertEqual(stale.exception.code, "day_changed")
        self.assertEqual(self.profile, before)
        expired = self.engine.public_state(self.profile, tomorrow)
        self.assertEqual(expired["game"]["status"], "expired")
        self.assertIsNone(expired["game"]["result_score"])
        for answer in self.answers_now:
            self.assertFalse(self.engine.can_define(self.profile, answer, tomorrow))
        self.assertEqual(expired["game"]["day"], self.day.isoformat())
        self.assertEqual(expired["day"], tomorrow.isoformat())
        self.assertEqual(expired["expires_at"], "2026-11-23T00:00:00Z")
        self.assertEqual(self.profile, before)
        self.assertIsNone(expired["game"]["boards"][1]["answer"])
        active = self.next_day()
        self.assertEqual(active["game"]["id"], f"{tomorrow}:0")
        self.assertEqual(active, self.engine.bootstrap(self.profile, self.day))
        self.assertIsNone(active["game"]["boards"][0]["answer"])
        self.assertFalse(self.engine.can_define(self.profile, solved, self.day))
        self.assertTrue(first.isdisjoint(self.answers_now))
        self.assertEqual(active["game"]["cycle"], 1)
        self.assertEqual(active["stats"]["played"], 0)
        self.assertEqual(active["stats"]["expired_solved_words"], 1)
        self.assertEqual(len(self.profile["deck"]), 2)
        self.solve()
        state = self.next_day()
        self.assertEqual(state["game"]["cycle"], 2)
        self.assertEqual(len(self.profile["deck"]), 6)
        self.assertEqual(len(self.profile["history"]), 3)
        self.assertEqual(state["stats"]["solved_words"], 5)

    def test_daily_reminder_and_automatic_new_day(self) -> None:
        """Напоминание зависит от результата первой партии своих суток."""
        completed = self.engine.first_game_completed
        self.assertFalse(completed({}, self.day))
        self.move("АРГОН")
        self.assertFalse(completed(self.profile, self.day))
        first_day = self.day
        self.day += timedelta(days=1)
        fresh = self.engine.bootstrap(self.profile, self.day)
        self.assertEqual(fresh["game"]["id"], f"{self.day}:0")
        self.assertEqual(fresh["game"]["status"], "in_progress")
        self.assertFalse(completed(self.profile, first_day))
        for _ in range(9):
            self.move("АРГОН")
        self.assertTrue(completed(self.profile, self.day))
        self.day += timedelta(days=1)
        self.assertFalse(completed(self.profile, self.day))
        state = self.engine.bootstrap(self.profile, self.day)
        self.assertEqual(state["game"]["id"], f"{self.day}:0")
        self.solve()
        self.assertTrue(completed(self.profile, self.day))

    def test_legacy_extras_do_not_replace_today_result_or_change_stats(self) -> None:
        """Вторая старая партия учитывается, но текущим остаётся первый итог."""
        daily = self.solve()
        first_answers = [board["answer"] for board in daily["game"]["boards"]]
        self.engine._deal(self.profile, self.day, 1)
        extra = self.profile["history"][-1]
        extra["guesses"] = list(extra["answers"])
        self.engine._deal(self.profile, self.day, 2)
        self.profile["history"][-1]["draft"] = "ПА"
        before = deepcopy(self.profile)

        state = self.engine.bootstrap(self.profile, self.day)
        self.assertEqual(state["game"], daily["game"])
        self.assertEqual((state["stats"]["played"], state["stats"]["wins"]), (2, 2))
        for answer in first_answers:
            self.assertTrue(self.engine.can_define(self.profile, answer, self.day))
        for answer in extra["answers"]:
            self.assertFalse(self.engine.can_define(self.profile, answer, self.day))
        with self.assertRaises(GameError) as finished:
            self.move("АРГОН")
        self.assertEqual(finished.exception.code, "game_finished")
        with self.assertRaises(GameError):
            self.engine.set_draft(self.profile, "А", self.day)
        with self.assertRaises(GameError) as rejected:
            self.engine.next_game(self.profile, self.day)
        self.assertEqual(rejected.exception.code, "daily_limit")
        self.assertEqual(before, self.profile)

        active = self.next_day()
        self.assertEqual(active["game"]["id"], f"{self.day}:0")
        self.assertEqual(active["stats"]["played"], 2)
        self.assertEqual(before["history"], self.profile["history"][:-1])


if __name__ == "__main__":
    unittest.main()
