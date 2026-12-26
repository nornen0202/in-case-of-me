"""Try-it sessions: one fictional household per visitor, each with its own clock.

A session runs the same `Engine`, state machine and outbox as the real app. Three things
differ: the clock moves when the visitor says so, one page shows everyone's inbox, and the
copy of the ledger's end is in a second table instead of Pinecone (demo/outside.py).
Nothing leaves the Sprite. A session is deleted 30 minutes after it was last used.
"""

from __future__ import annotations

import secrets
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.gate import may_read
from app.inbox import Letter, letters
from core import anchor, ledger, machine
from core.anchor import Anchor, Finding
from core.clock import Clock, SimulatedClock, SystemClock
from core.engine import Engine, Profile, UnknownHousehold
from core.machine import Config, ContactConfirm, Event, OwnerCheckIn, Phase, State
from core.replay import Replay
from core.outbox import Dispatcher, Inbox
from core.store import Store
from demo.outside import SCHEMA, OutsideTable, clear_disk, copy_disk, put_back

PROFILE = Profile(owner_name="Evelyn", contact_name="Ruth", family_names={"daniel": "Daniel"})
NAMES = {"owner": "Evelyn", "contact": "Ruth", "daniel": "Daniel"}

MAX_SKIP = timedelta(days=60)
KEEP_FOR = timedelta(minutes=30)
MAX_SESSIONS = 500


@dataclass(frozen=True)
class Checkpoint:
    saved_at: datetime  # on the visitor's clock
    phase: Phase
    prevented: str | None  # after a restore: "opened" or "shown", if the copy outside stopped that


@dataclass(frozen=True)
class View:
    session_id: str
    started_at: datetime
    now: datetime
    state: State
    inboxes: dict[str, list[Letter]]  # by recipient, newest first
    history: list[ledger.Entry]  # newest first, events only
    disk: Anchor  # the end of the ledger as it is on the disk
    outside: Anchor | None  # and as it is in the copy that a restore leaves alone
    fits: bool
    checkpoint: Checkpoint | None


class DemoSessions:
    def __init__(self, path: str | Path, clock: Clock | None = None) -> None:
        """`clock` is the real one. It decides only when a session is forgotten."""
        self.store = Store(path, disposable=True)
        self._real = clock or SystemClock()
        self._one_at_a_time = threading.RLock()
        self._outside = OutsideTable(self.store)
        with self.store.transaction() as db:
            for statement in SCHEMA:  # files made before these tables existed get them here
                db.execute(statement)

    def create(self) -> str:
        session_id = secrets.token_urlsafe(24)
        start = datetime.now(timezone.utc).replace(hour=9, minute=0, second=0, microsecond=0)
        with self._one_at_a_time:
            self.forget_old_sessions()
            clock = SimulatedClock(start)
            engine = Engine(self.store, clock, self._outside)
            engine.enrol(Config(household_id=session_id, family_ids=("daniel",)), PROFILE)
            with self.store.transaction() as db:
                db.execute(
                    "INSERT INTO demo_sessions VALUES (?, ?, ?, ?)",
                    (session_id, start.isoformat(), start.isoformat(), self._real.now().isoformat()),
                )
            self._deliver(session_id, engine)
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
                if not _is_new(db, session_id, request_id):
                    return
            target = clock.now() + delta
            Replay(engine, session_id).tick_until(target, lambda: self._deliver(session_id, engine))
            self._save(session_id, clock)

    def send(self, session_id: str, event: Event, request_id: str) -> None:
        with self._one_at_a_time:
            engine, clock = self._open(session_id)
            config, before = engine.load(session_id)
            fitted = self._fits(session_id)
            after, _ = engine.handle(session_id, event, request_id=request_id)
            if isinstance(event, ContactConfirm) and not fitted and after.phase is not Phase.RELEASED:
                # The same rules, asked without the copy outside.
                if machine.step(config, before, event, clock.now())[0].phase is Phase.RELEASED:
                    self._note_prevented(session_id, "opened")
            self._deliver(session_id, engine)
            self._save(session_id, clock)

    def save_checkpoint(self, session_id: str, request_id: str) -> None:
        """Keeps a copy of this session's disk. There is one, and a new one replaces it."""
        with self._one_at_a_time:
            engine, clock = self._open(session_id)
            _, state = engine.load(session_id)
            with self.store.transaction() as db:
                if not _is_new(db, session_id, request_id):
                    return
                db.execute(
                    "INSERT OR REPLACE INTO demo_checkpoints VALUES (?, ?, ?, NULL, ?)",
                    (session_id, clock.now().isoformat(), state.phase.value, copy_disk(db, session_id)),
                )
            self._save(session_id, clock)

    def restore(self, session_id: str, request_id: str) -> None:
        """Puts the disk back. The clock goes on, and the copy outside stays as it is."""
        with self._one_at_a_time:
            _, clock = self._open(session_id)
            with self.store.transaction() as db:
                kept = db.execute("SELECT disk FROM demo_checkpoints WHERE id = ?", (session_id,)).fetchone()
                if kept is None or not _is_new(db, session_id, request_id):
                    return
                put_back(db, session_id, kept[0])
                _is_new(db, session_id, request_id)  # the restore took this back too
                db.execute("UPDATE demo_checkpoints SET prevented = NULL WHERE id = ?", (session_id,))
            self._save(session_id, clock)

    def create_after_a_restore(self) -> str:
        """A new session at the moment that matters: Ruth is asked, and Evelyn's answer is erased."""
        session_id = self.create()
        press = lambda: secrets.token_urlsafe(12)
        self.skip(session_id, timedelta(days=24), press())
        self.save_checkpoint(session_id, press())
        self.skip(session_id, timedelta(hours=1), press())
        self.send(session_id, OwnerCheckIn(), press())
        self.restore(session_id, press())
        return session_id

    def may_read(self, session_id: str) -> bool:
        """The same gate as for a real family's link."""
        with self._one_at_a_time:
            engine, _ = self._open(session_id)
            on_disk = engine.load(session_id)[1].phase is Phase.RELEASED
            shown = may_read(engine, session_id)
            if on_disk and not shown:
                self._note_prevented(session_id, "shown")
                self._deliver(session_id, engine)
            return shown

    def view(self, session_id: str) -> View:
        with self._one_at_a_time:
            engine, clock = self._open(session_id)
            _, state = engine.load(session_id)
            with self.store.reading() as db:
                history = [e for e in ledger.entries(db, session_id) if e.kind != "Delivered"]
                disk = anchor.end_of(db, session_id, state.phase.value)
                kept = db.execute(
                    "SELECT saved_at, phase, prevented FROM demo_checkpoints WHERE id = ?", (session_id,)
                ).fetchone()
            started = datetime.fromisoformat(self._row(session_id)[0])
            inboxes = {who: letters(self.store, session_id, who, PROFILE) for who in NAMES}
            checkpoint = Checkpoint(datetime.fromisoformat(kept[0]), Phase(kept[1]), kept[2]) if kept else None
            return View(
                session_id, started, clock.now(), state, inboxes, history[::-1],
                disk, self._outside.read(session_id), self._fits(session_id), checkpoint,
            )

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
        return Engine(self.store, clock, self._outside), clock

    def _deliver(self, session_id: str, engine: Engine) -> None:
        """What the real app does after every event: deliver, then bring the copy outside up to date."""
        Dispatcher(engine, {"inbox": Inbox(engine)}).run_once(session_id)
        engine.catch_up(session_id)

    def _fits(self, session_id: str) -> bool:
        with self.store.reading() as db:
            return anchor.compare(db, session_id, self._outside.read(session_id)) is not Finding.MISMATCH

    def _note_prevented(self, session_id: str, what: str) -> None:
        with self.store.transaction() as db:
            db.execute("UPDATE demo_checkpoints SET prevented = ? WHERE id = ?", (what, session_id))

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
                clear_disk(db, session_id)
                for table in ("demo_sessions", "demo_outside", "demo_checkpoints"):
                    db.execute(f"DELETE FROM {table} WHERE id = ?", (session_id,))


def _is_new(db: sqlite3.Connection, session_id: str, request_id: str) -> bool:
    """False if this form was sent before."""
    return bool(db.execute("INSERT OR IGNORE INTO requests VALUES (?, ?)", (session_id, request_id)).rowcount)
