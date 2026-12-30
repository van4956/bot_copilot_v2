"""Общий календарь ответов 5БУКВ и КВОРДЛИ по локальной игровой дате."""

from datetime import date
from functools import lru_cache
from hashlib import sha256

CALENDAR_START = date(2026, 12, 29)
BOARD_COUNT = 4


@lru_cache(maxsize=8)
def _order(words: tuple[str, ...], game: str, cycle: int) -> tuple[str, ...]:
    """Перемешивает цикл одинаково в обоих API независимо от порядка JSON."""
    prefix = f"daily-v1:{game}:{cycle}:".encode()
    ordered = sorted(words, key=lambda word: sha256(prefix + word.encode()).digest())
    return tuple(ordered)


def _single(words: tuple[str, ...], offset: int) -> str:
    """Возвращает ответ 5БУКВ по номеру дня с начала календаря."""
    cycle, index = divmod(offset, len(words))
    return _order(words, "wordli", cycle)[index]


def daily_word(words: tuple[str, ...], day: date) -> str:
    """Возвращает общее слово на переданную игровую дату."""
    return _single(words, (day - CALENDAR_START).days)


@lru_cache(maxsize=4)
def _quordle_cycle(words: tuple[str, ...], cycle: int) -> tuple[str, ...]:
    """Собирает полные четвёрки без совпадений с 5БУКВ в тот же день."""
    days, spare = divmod(len(words), BOARD_COUNT)
    deck = list(_order(words, "quordle", cycle))
    for index in range(days):
        start = index * BOARD_COUNT
        single = _single(words, cycle * days + index)
        if single not in deck[start:start + BOARD_COUNT]:
            continue
        conflict = deck.index(single, start, start + BOARD_COUNT)
        # Используем запасную карту. Если остатка нет, в этом цикле все
        # ответы 5БУКВ различны: обмен с соседней четвёркой безопасен.
        swap = days * BOARD_COUNT if spare else (start + BOARD_COUNT) % len(words)
        deck[conflict], deck[swap] = deck[swap], deck[conflict]
    return tuple(deck[:days * BOARD_COUNT])


def daily_boards(words: tuple[str, ...], day: date) -> tuple[int, list[str]]:
    """Возвращает номер общего цикла и отдельную копию четырёх полей."""
    if len(words) <= BOARD_COUNT:
        raise ValueError("Для двух игр нужно минимум пять разных ответов.")
    cycle, index = divmod((day - CALENDAR_START).days, len(words) // BOARD_COUNT)
    start = index * BOARD_COUNT
    deck = _quordle_cycle(words, cycle)
    return cycle + 1, list(deck[start:start + BOARD_COUNT])
