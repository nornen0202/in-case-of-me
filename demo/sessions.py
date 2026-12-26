"""Try-it sessions: one fictional household per visitor, each with its own clock.

A session runs the same `Engine`, state machine and outbox as the real app. Only two
things differ: the clock moves when the visitor says so, and one page shows everyone's inbox.
Nothing leaves the Sprite. A session is deleted 30 minutes after it was last used.
"""

from __future__ import annotations

import secrets
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.inbox import Letter, letters
from core import ledger
from core.clock import Clock, SimulatedClock, SystemClock
from core.engine import Engine, Profile, UnknownHousehold
from core.machine import Config, Event, State
from core.replay import Replay
from core.outbox import Dispatcher, Inbox
from core.store import Store

PROFILE = Profile(owner_name="Evelyn", contact_name="Ruth", family_names={"daniel": "Daniel"})
NAMES = {"owner": "Evelyn", "contact": "Ruth", "daniel": "Daniel"}

MAX_SKIP = timedelta(days=60)
KEEP_FOR = timedelta(minutes=30)
MAX_SESSIONS = 500


@dataclass(frozen=True)
class View:
    session_id: str
    started_at: datetime
    now: datetime
    state: State
    inboxes: dict[str, list[Letter]]  # by recipient, newest first
    history: list[ledger.Entry]  # newest first, events only


class DemoSessions:
    def __init__(self, path: str | Path, clock: Clock | None = None) -> None:
        """`clock` is the real one. It decides only when a session is forgotten."""
        self.store = Store(path, disposable=True)
        self._real = clock or SystemClock()
        self._one_at_a_time = threading.RLock()

    def create(self) -> str:
        session_id = secrets.token_urlsafe(24)
        start = datetime.now(timezone.utc).replace(hour=9, minute=0, second=0, microsecond=0)
        with self._one_at_a_time:
            self.forget_old_sessions()
            clock = SimulatedClock(start)
            engine = Engine(self.store, clock)
            engine.enrol(Config(household_id=session_id, family_ids=("daniel",)), PROFILE)
            with self.store.transaction() as db:
                db.execute(
                    "INSERT INTO demo_sessions VALUES (?, ?, ?, ?)",
                    (session_id, start.isoformat(), start.isoformat(), self._real.now().isoformat()),
                )
            self._deliver(session_id, clock)
        return session_id

    def exists(self, session_id: str | None) -> bool:
        row = self._row(session_id) if session_id else None
        return row is not None and self._real.now() - datetime.fromisoformat(row[2]) < KEEP_FOR

    def skip(self, session_id: str, delta: timedelta, request_id: str) -> None:
        """Move the clock forward, stopping wherever the scheduled wake-up would act."""
        if not timedelta(0) < delta <= MAX_SKIP:
            raise ValueError("skip must be between 0 and 60 days")
        with self._one_at_a_time:
            engine, clock = self._open(session_id)
            with self.store.transaction() as db:
                if not db.execute("INSERT OR IGNORE INTO requests VALUES (?, ?)", (session_id, request_id)).rowcount:
                    return
            target = clock.now() + delta
            Replay(engine, session_id).tick_until(target, lambda: self._deliver(session_id, clock))
            self._save(session_id, clock)

    def send(self, session_id: str, event: Event, request_id: str) -> None:
        with self._one_at_a_time:
            engine, clock = self._open(session_id)
            engine.handle(session_id, event, request_id=request_id)
            self._deliver(session_id, clock)
            self._save(session_id, clock)

    def view(self, session_id: str) -> View:
        with self._one_at_a_time:
            engine, clock = self._open(session_id)
            _, state = engine.load(session_id)
            with self.store.reading() as db:
                history = [e for e in ledger.entries(db, session_id) if e.kind != "Delivered"]
            started = datetime.fromisoformat(self._row(session_id)[0])
            inboxes = {who: letters(self.store, session_id, who, PROFILE) for who in NAMES}
        return View(session_id, started, clock.now(), state, inboxes, history[::-1])

    # --- Internals ---

    def _row(self, session_id: str) -> tuple[str, str, str] | None:
        with self.store.reading() as db:
            return db.execute(
                "SELECT started_at, simulated_now, last_used FROM demo_sessions WHERE id = ?", (session_id,)
            ).fetchone()

    def _open(self, session_id: str) -> tuple[Engine, SimulatedClock]:
        row = self._row(session_id)
        if row is None:
            raise UnknownHousehold(session_id)
        clock = SimulatedClock(datetime.fromisoformat(row[1]))
        return Engine(self.store, clock), clock

    def _deliver(self, session_id: str, clock: SimulatedClock) -> None:
        engine = Engine(self.store, clock)
        Dispatcher(engine, {"inbox": Inbox(engine)}).run_once(session_id)

    def _save(self, session_id: str, clock: SimulatedClock) -> None:
        with self.store.transaction() as db:
            db.execute(
                "UPDATE demo_sessions SET simulated_now = ?, last_used = ? WHERE id = ?",
                (clock.now().isoformat(), self._real.now().isoformat(), session_id),
            )

    def forget_old_sessions(self) -> None:
        """Runs when a session starts and on every scheduled wake-up."""
        cutoff = (self._real.now() - KEEP_FOR).isoformat()
        with self.store.transaction() as db:
            old = db.execute(
                "SELECT id FROM demo_sessions WHERE last_used <= ? OR id NOT IN"
                " (SELECT id FROM demo_sessions ORDER BY last_used DESC LIMIT ?)",
                (cutoff, MAX_SESSIONS - 1),
            ).fetchall()
            for (session_id,) in old:
                db.execute("DELETE FROM demo_sessions WHERE id = ?", (session_id,))
                db.execute("DELETE FROM households WHERE id = ?", (session_id,))
                for table in ("ledger", "outbox", "tokens", "requests", "inbox"):
                    db.execute(f"DELETE FROM {table} WHERE household_id = ?", (session_id,))
