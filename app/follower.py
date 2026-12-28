"""Brings the copy outside up to date after a request that could not.

An answer is saved on the disk first, and the request then has two seconds for the copy in
Pinecone. If that was not enough, this goes on in the background, with room for one slow
read and one slow write in every try. So a restore in the next hour does not find a copy
that never heard of the answer. The hourly tick stays the last resort: also when the Sprite
falls asleep in between, or this gives up.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable

from core.engine import Engine
from gateway.anchors import CALL_SECONDS, PineconeAnchors

KEEP_TRYING_SECONDS = 30.0
# A read and a write, however slow, as a call starts only if CALL_SECONDS are left. The database is locked meanwhile.
TRY_SECONDS = 2 * CALL_SECONDS + 0.5
PAUSE_SECONDS = 3.0  # and free for everyone else in between
UNFINISHED = ("behind", "unreadable")  # a mismatch is for the next tick


class Follower:
    def __init__(
        self, engine: Engine, anchors: PineconeAnchors | None, *,
        clock: Callable[[], float] = time.monotonic, pause: Callable[[float], object] | None = None,
    ) -> None:
        self._engine, self._anchors, self._clock = engine, anchors, clock
        self._stopped = threading.Event()
        self._pause = pause or self._stopped.wait
        self._lock = threading.Lock()
        self._again: dict[str, bool] = {}  # by household at work: whether something new came in meanwhile
        self._threads: dict[str, threading.Thread] = {}

    def follow_up(self, household_id: str, outside: str) -> None:
        """`outside` is what `Engine.catch_up` said at the end of the request. Returns at once."""
        if self._anchors is None or outside not in UNFINISHED or self._stopped.is_set():
            return
        with self._lock:
            if household_id in self._again:
                self._again[household_id] = True
                return
            self._again[household_id] = False
            thread = threading.Thread(target=self._work, args=(household_id,), daemon=True)
            self._threads[household_id] = thread
        thread.start()

    def _work(self, household_id: str) -> None:
        try:
            while True:
                self._try_until_it_fits(household_id)
                with self._lock:
                    if self._stopped.is_set() or not self._again[household_id]:
                        del self._again[household_id]
                        return
                    self._again[household_id] = False
        except BaseException:
            with self._lock:
                self._again.pop(household_id, None)
            raise

    def _try_until_it_fits(self, household_id: str) -> None:
        ends = self._clock() + KEEP_TRYING_SECONDS
        while not self._stopped.is_set() and (left := ends - self._clock()) > 0:
            # First wait for the connection, with no lock on the database.
            if self._anchors.wake_up(household_id, left) and not self._stopped.is_set():
                with self._anchors.within(TRY_SECONDS):
                    if self._engine.catch_up(household_id) not in UNFINISHED:
                        return
            self._pause(PAUSE_SECONDS)

    def wait(self, seconds: float | None = None) -> None:
        for thread in list(self._threads.values()):
            thread.join(seconds)

    def close(self) -> None:
        """Before the database is closed."""
        self._stopped.set()
        self.wait(TRY_SECONDS + 1)
