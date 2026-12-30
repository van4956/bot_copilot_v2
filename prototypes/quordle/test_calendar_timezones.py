"""Проверки общего календаря 5БУКВ и КВОРДЛИ без БД и сети."""

import unittest
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from prototypes.quordle.engine import QuordleEngine
from prototypes.quordle.storage import _game_period as quordle_period
from prototypes.wordli.daily_calendar import CALENDAR_START
from prototypes.wordli.engine import LocalGameEngine
from prototypes.wordli.storage import _game_period as wordli_period


class CalendarTimezoneTest(unittest.TestCase):
    """Проверяет смену заданий по местному времени двух игроков."""

    def setUp(self) -> None:
        """Создаёт независимые истории игроков для обеих игр."""
        self.wordli = LocalGameEngine()
        self.quordle = QuordleEngine()
        self.histories: dict[int, list] = {1: [], 2: []}
        self.profiles: dict[int, dict] = {1: {}, 2: {}}

    def _open_games(
        self,
        player: int,
        zone: str,
        now: datetime,
        expected_day: date,
        expires: datetime,
    ) -> tuple[str, tuple[str, ...]]:
        """Проверяет границы суток и читает ответы из внутренних историй."""
        history = self.histories[player]
        profile = self.profiles[player]
        single = wordli_period(now, ZoneInfo(zone), history)
        multi = quordle_period(now, zone, profile)
        self.assertEqual(single, (expected_day, expires))
        self.assertEqual(multi, (expected_day, expires))

        word = self.wordli.bootstrap(history, single[0], player_id=player)
        boards = self.quordle.bootstrap(profile, multi[0])
        self.assertEqual(word["game"]["day"], expected_day.isoformat())
        self.assertEqual(boards["game"]["day"], expected_day.isoformat())
        self.histories[player] = word["history"]
        return (
            word["history"][-1]["answer"],
            tuple(profile["history"][-1]["answers"]),
        )

    def test_local_six_and_shared_answers(self) -> None:
        """В 06:00 каждый получает те же задания, но с разницей в час."""
        day = CALENDAR_START + timedelta(days=3)
        one_day = timedelta(days=1)
        second = timedelta(seconds=1)
        yesterday = day - one_day
        tbilisi, moscow = "Asia/Tbilisi", "Europe/Moscow"
        east = datetime.combine(day, time(2), timezone.utc)
        west = datetime.combine(day, time(3), timezone.utc)

        old = self._open_games(1, tbilisi, east - second, yesterday, east)
        new = self._open_games(1, tbilisi, east, day, east + one_day)
        self.assertNotEqual(old[0], new[0])
        self.assertNotEqual(old[1], new[1])

        # В Москве ещё 05:00, а открытый в Тбилиси день не откатывается.
        self.assertEqual(
            self._open_games(2, moscow, east, yesterday, west), old
        )
        self.assertEqual(
            self._open_games(1, moscow, east, day, west + one_day), new
        )
        self.assertEqual(
            self._open_games(2, moscow, west - second, yesterday, west), old
        )
        self.assertEqual(
            self._open_games(2, moscow, west, day, west + one_day), new
        )
