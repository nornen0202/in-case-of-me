"""Try-it sessions: one fictional household per visitor, each with its own clock.

A session runs the same `Engine`, state machine and outbox as the real app. Only two
things differ: the clock moves when the visitor says so, and messages land in a table
that the page shows as a phone and a mailbox. Nothing leaves the Sprite.
"""

from __future__ import annotations

import secrets
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.messages import render
from core import ledger
from core.clock import SimulatedClock, SystemClock
from core.engine import Engine, Profile, UnknownHousehold
from core.machine import Config, Event, State
from core.replay import Replay
from core.outbox import Dispatcher, Outgoing
from core.store import Store

PROFILE = Profile(owner_name="Evelyn", contact_name="Ruth", family_names={"daniel": "Daniel"})
NAMES = {"owner": "Evelyn", "contact": "Ruth", "daniel": "Daniel"}

MAX_SKIP = timedelta(days=60)
KEEP_FOR = timedelta(hours=48)
MAX_SESSIONS = 500

@dataclass(frozen=True)
class Message:
    at: datetime
    channel: str
    recipient: str
    template: str
    subject: str
    body: str


@dataclass(frozen=True)
class View:
    session_id: str
    started_at: datetime
    now: datetime
    state: State
    messages: list[Message]  # newest first
    history: list[ledger.Entry]  # newest first, events only


class OnScreenSink:
    """Delivers to the page. The unique key makes a repeated delivery harmless."""

    accepts_idempotency_key = True

    def __init__(self, store: Store, clock: SimulatedClock) -> None:
        self.store, self.clock = store, clock

    def deliver(self, message: Outgoing) -> None:
        text = render(message.template, message.recipient, PROFILE)
        with self.store.transaction() as db:
            db.execute(
                "INSERT OR IGNORE INTO demo_messages"
                " (key, session_id, at, channel, recipient, template, subject, body)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (message.key, message.household_id, self.clock.now().isoformat(), message.channel,
                 message.recipient, message.template, text.subject, text.body),
            )


class DemoSessions:
    def __init__(self, path: str | Path) -> None:
        self.store = Store(path, disposable=True)
        self._one_at_a_time = threading.RLock()

    def create(self) -> str:
        session_id = secrets.token_urlsafe(24)
        start = datetime.now(timezone.utc).replace(hour=9, minute=0, second=0, microsecond=0)
        with self._one_at_a_time:
            self._forget_old_sessions()
            clock = SimulatedClock(start)
            engine = Engine(self.store, clock)
            engine.enrol(Config(household_id=session_id, family_ids=("daniel",),
                                owner_channels=("push",), contact_channels=("email",),
                                family_channels=("email",)), PROFILE)
            with self.store.transaction() as db:
                db.execute(
                    "INSERT INTO demo_sessions VALUES (?, ?, ?, ?)",
                    (session_id, start.isoformat(), start.isoformat(), SystemClock().now().isoformat()),
                )
            self._deliver(session_id, clock)
        return session_id

    def exists(self, session_id: str | None) -> bool:
        return bool(session_id) and self._row(session_id) is not None

    def skip(self, session_id: str, delta: timedelta) -> None:
        """Move the clock forward, stopping wherever the scheduled wake-up would act."""
        if not timedelta(0) < delta <= MAX_SKIP:
            raise ValueError("skip must be between 0 and 60 days")
        with self._one_at_a_time:
            engine, clock = self._open(session_id)
            target = clock.now() + delta
            Replay(engine, session_id).tick_until(target, lambda: self._deliver(session_id, clock))
            self._save(session_id, clock)

    def send(self, session_id: str, event: Event) -> None:
        with self._one_at_a_time:
            engine, clock = self._open(session_id)
            engine.handle(session_id, event)
            self._deliver(session_id, clock)
            self._save(session_id, clock)

    def view(self, session_id: str) -> View:
        with self._one_at_a_time:
            engine, clock = self._open(session_id)
            _, state = engine.load(session_id)
            with self.store.reading() as db:
                rows = db.execute(
                    "SELECT at, channel, recipient, template, subject, body FROM demo_messages"
                    " WHERE session_id = ? ORDER BY position DESC",
                    (session_id,),
                ).fetchall()
                history = [e for e in ledger.entries(db, session_id) if e.kind != "Delivered"]
            started = datetime.fromisoformat(self._row(session_id)[0])
        messages = [Message(datetime.fromisoformat(r[0]), *r[1:]) for r in rows]
        return View(session_id, started, clock.now(), state, messages, history[::-1])

    # --- Internals ---

    def _row(self, session_id: str) -> tuple[str, str] | None:
        with self.store.reading() as db:
            return db.execute(
                "SELECT started_at, simulated_now FROM demo_sessions WHERE id = ?", (session_id,)
            ).fetchone()

    def _open(self, session_id: str) -> tuple[Engine, SimulatedClock]:
        row = self._row(session_id)
        if row is None:
            raise UnknownHousehold(session_id)
        clock = SimulatedClock(datetime.fromisoformat(row[1]))
        return Engine(self.store, clock), clock

    def _deliver(self, session_id: str, clock: SimulatedClock) -> None:
        sink = OnScreenSink(self.store, clock)
        Dispatcher(Engine(self.store, clock), {"push": sink, "email": sink}).run_once(session_id)

    def _save(self, session_id: str, clock: SimulatedClock) -> None:
        with self.store.transaction() as db:
            db.execute(
                "UPDATE demo_sessions SET simulated_now = ?, last_used = ? WHERE id = ?",
                (clock.now().isoformat(), SystemClock().now().isoformat(), session_id),
            )

    def _forget_old_sessions(self) -> None:
        cutoff = (SystemClock().now() - KEEP_FOR).isoformat()
        with self.store.transaction() as db:
            old = db.execute(
                "SELECT id FROM demo_sessions WHERE last_used < ? OR id NOT IN"
                " (SELECT id FROM demo_sessions ORDER BY last_used DESC LIMIT ?)",
                (cutoff, MAX_SESSIONS - 1),
            ).fetchall()
            for (session_id,) in old:
                db.execute("DELETE FROM demo_sessions WHERE id = ?", (session_id,))
                db.execute("DELETE FROM demo_messages WHERE session_id = ?", (session_id,))
                db.execute("DELETE FROM households WHERE id = ?", (session_id,))
                for table in ("ledger", "outbox", "tokens"):
                    db.execute(f"DELETE FROM {table} WHERE household_id = ?", (session_id,))
