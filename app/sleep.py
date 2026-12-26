"""How long this computer has been asleep, read from two of its clocks.

While a Sprite sleeps, Linux's CLOCK_MONOTONIC stands still and CLOCK_BOOTTIME goes on
(measured, V10). So their difference is the time asleep since the start. Nothing runs in the
background for this: the clocks are read when a request comes in, and by every tick.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass

# A Sprite falls asleep about half a minute after the last use. If it was awake for longer than
# this since we last looked, something else woke it, and no visit gets the credit.
MOST_SECONDS_AWAKE = 60
LEAST_SECONDS_ASLEEP = 5
SHOW_FOR_SECONDS = 30


def read_clocks() -> list[float] | None:
    """[awake, total] seconds since the start. None where the system has no such clocks."""
    try:
        return [time.clock_gettime(time.CLOCK_MONOTONIC), time.clock_gettime(time.CLOCK_BOOTTIME)]
    except AttributeError:
        return None


@dataclass(frozen=True)
class Nap:
    """What is known at one request."""

    just_woke_after: float | None  # seconds asleep, if this visit or one just before it woke the Sprite
    asleep: float  # seconds asleep since the start
    total: float  # seconds since the start


class SleepWatch:
    def __init__(self, clocks: Callable[[], Sequence[float] | None] = read_clocks) -> None:
        self._clocks, self._lock = clocks, threading.Lock()
        self._seen = clocks()
        self._woke: tuple[float, float] | None = None  # (awake clock at that moment, seconds asleep)

    def look(self, last_tick: Sequence[float] | None = None) -> Nap | None:
        """Call at every request. `last_tick` is what the last tick read: it may have been awake later."""
        now = self._clocks()
        if now is None:
            return None
        with self._lock:
            known = [c for c in (self._seen, last_tick) if c and c[0] <= now[0] and c[1] <= now[1]]
            if known:
                before = max(known, key=lambda c: c[1])
                awake = now[0] - before[0]
                asleep = now[1] - before[1] - awake
                if asleep >= LEAST_SECONDS_ASLEEP:
                    self._woke = (now[0], asleep) if awake <= MOST_SECONDS_AWAKE else None
            self._seen = now
            fresh = self._woke and 0 <= now[0] - self._woke[0] <= SHOW_FOR_SECONDS
            return Nap(self._woke[1] if fresh else None, now[1] - now[0], now[1])


def in_words(seconds: float) -> str:
    minutes = round(seconds / 60)
    if minutes < 1:
        return f"{round(seconds)} seconds"
    if minutes < 100:
        return f"{minutes} minute{'s' * (minutes != 1)}"
    hours = round(minutes / 60)
    return f"{hours} hours" if hours < 48 else f"{round(hours / 24)} days"
