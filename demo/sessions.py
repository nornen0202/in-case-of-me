"""Try-it sessions: one fictional household per visitor, each with its own clock.

A session runs the same `Engine`, state machine and outbox as the real app. Three things
differ: the clock moves when the visitor says so, one page shows everyone's inbox, and the
copy of the ledger's end is in a second table instead of Pinecone (demo/outside.py).
Nothing leaves the Sprite. A session is deleted 30 minutes after it was last used, or earlier
if there is no room for a new visitor and nobody has used it for 5 minutes.
"""

from __future__ import annotations

import secrets
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import closing, contextmanager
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

MAX_SKIP = timedelta(days=21)  # what the longest button on the page sends
LONGEST_STORY = timedelta(days=2 * 365)  # on the visitor's clock. The work grows with the ledger
MOST_PRESSES = 300  # in one session, for the same reason. Two years in the longest steps take 34
KEEP_FOR = timedelta(minutes=30)
MAX_SESSIONS = 500
IN_USE = timedelta(minutes=5)  # a session used since then is not deleted for a new one
WAIT_SECONDS = 2.0  # for the visitors before you
MAX_WAITING = 20  # at once, so that they never take all the threads of the web server (40)


class NoRoom(RuntimeError):
    """Every session is in use, so nobody new can start one for a few minutes."""


class Busy(RuntimeError):
    """Others are being served. Nothing has changed."""


class StoryEnds(RuntimeError):
    """The visitor's clock cannot go further than `LONGEST_STORY`. Nothing has changed."""


class TooManyPresses(RuntimeError):
    """This session has had `MOST_PRESSES`. Nothing has changed."""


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
    ledger: list[ledger.Entry]  # oldest first
    disk: Anchor  # the end of the ledger as it is on the disk
    outside: Anchor | None  # and as it is in the copy that a restore leaves alone
    fits: bool
    checkpoint: Checkpoint | None


class DemoSessions:
    def __init__(self, path: str | Path, clock: Clock | None = None) -> None:
        """`clock` is the real one. It decides only when a session is forgotten."""
        self.store = Store(path, disposable=True)
        self._real = clock or SystemClock()
        self._lock, self._waiting = threading.Lock(), threading.BoundedSemaphore(MAX_WAITING)
        self._first: View | None = None
        self._outside = OutsideTable(self.store)
        with self.store.transaction() as db:
            for statement in SCHEMA:  # files made before these tables existed get them here
                db.execute(statement)

    @contextmanager
    def _one_at_a_time(self) -> Iterator[None]:
        if not self._waiting.acquire(blocking=False):
            raise Busy
        try:
            if not self._lock.acquire(timeout=WAIT_SECONDS):
                raise Busy
            try:
                yield
            finally:
                self._lock.release()
        finally:
            self._waiting.release()

    def first_view(self) -> View:
        """What a new session looks like, for someone who has not pressed anything yet.

        It is made in memory once a day and is the same for everyone. Nothing is stored for them.
        """
        first = self._first
        if first is None or first.started_at.date() != datetime.now(timezone.utc).date():
            blank = DemoSessions(":memory:", self._real)
            with closing(blank.store):
                self._first = first = blank.view(blank.create())
        return first

    def create(self) -> str:
        session_id = secrets.token_urlsafe(24)
        start = datetime.now(timezone.utc).replace(hour=9, minute=0, second=0, microsecond=0)
        with self._one_at_a_time():
            self.forget_old_sessions()
            self._make_room()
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
            raise ValueError(f"skip must be between 0 and {MAX_SKIP.days} days")
        with self._one_at_a_time():
            engine, clock = self._open(session_id)
            self._one_more(session_id)
            target = clock.now() + delta
            if target - datetime.fromisoformat(self._row(session_id)[0]) > LONGEST_STORY:
                raise StoryEnds
            with self.store.transaction() as db:
                if not _is_new(db, session_id, request_id):
                    return
            Replay(engine, session_id).tick_until(target, lambda: self._deliver(session_id, engine))
            self._save(session_id, clock)

    def send(self, session_id: str, event: Event, request_id: str) -> None:
        with self._one_at_a_time():
            engine, clock = self._open(session_id)
            self._one_more(session_id)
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
        with self._one_at_a_time():
            engine, clock = self._open(session_id)
            self._one_more(session_id)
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
        with self._one_at_a_time():
            _, clock = self._open(session_id)
            self._one_more(session_id)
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
        self.skip(session_id, timedelta(days=21), press())
        self.skip(session_id, timedelta(days=3), press())
        self.save_checkpoint(session_id, press())
        self.skip(session_id, timedelta(hours=1), press())
        self.send(session_id, OwnerCheckIn(), press())
        self.restore(session_id, press())
        return session_id

    def may_read(self, session_id: str) -> bool:
        """The same gate as for a real family's link. Reading counts as using the session."""
        with self._one_at_a_time():
            engine, clock = self._open(session_id)
            on_disk = engine.load(session_id)[1].phase is Phase.RELEASED
            shown, _ = may_read(engine, session_id)
            if on_disk and not shown:
                self._note_prevented(session_id, "shown")
                self._deliver(session_id, engine)
            self._save(session_id, clock)
            return shown

    def view(self, session_id: str) -> View:
        with self._one_at_a_time():
            engine, clock = self._open(session_id)
            _, state = engine.load(session_id)
            with self.store.reading() as db:
                entries = ledger.entries(db, session_id)
                disk = anchor.end_of(db, session_id, state.phase.value)
                kept = db.execute(
                    "SELECT saved_at, phase, prevented FROM demo_checkpoints WHERE id = ?", (session_id,)
                ).fetchone()
            started = datetime.fromisoformat(self._row(session_id)[0])
            inboxes = {who: letters(self.store, session_id, who, PROFILE) for who in NAMES}
            checkpoint = Checkpoint(datetime.fromisoformat(kept[0]), Phase(kept[1]), kept[2]) if kept else None
            return View(
                session_id, started, clock.now(), state, inboxes, entries,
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

    def _one_more(self, session_id: str) -> None:
        """Every form that was sent has a row in `requests`. A restore takes back only what came after the save."""
        with self.store.reading() as db:
            sent = db.execute("SELECT count(*) FROM requests WHERE household_id = ?", (session_id,)).fetchone()[0]
        if sent >= MOST_PRESSES:
            raise TooManyPresses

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
        with self.store.transaction() as db:
            for (session_id,) in _unused(db, self._real.now() - KEEP_FOR):
                _delete(db, session_id)

    def _make_room(self) -> None:
        """For one more. Those that were not used for the longest time go first."""
        with self.store.transaction() as db:
            too_many = db.execute("SELECT count(*) FROM demo_sessions").fetchone()[0] + 1 - MAX_SESSIONS
            if too_many <= 0:
                return
            unused = _unused(db, self._real.now() - IN_USE)[:too_many]
            if len(unused) < too_many:
                raise NoRoom
            for (session_id,) in unused:
                _delete(db, session_id)


def _unused(db: sqlite3.Connection, since: datetime) -> list[tuple[str]]:
    return db.execute(
        "SELECT id FROM demo_sessions WHERE last_used <= ? ORDER BY last_used", (since.isoformat(),)
    ).fetchall()


def _delete(db: sqlite3.Connection, session_id: str) -> None:
    clear_disk(db, session_id)
    for table in ("demo_sessions", "demo_outside", "demo_checkpoints"):
        db.execute(f"DELETE FROM {table} WHERE id = ?", (session_id,))


def _is_new(db: sqlite3.Connection, session_id: str, request_id: str) -> bool:
    """False if this form was sent before."""
    return bool(db.execute("INSERT OR IGNORE INTO requests VALUES (?, ?)", (session_id, request_id)).rowcount)
