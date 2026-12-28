"""SQLite storage shared by the engine and the outbox."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from core import ledger
from core.compat import FORMAT, IncompatibleDatabase, check_existing

SCHEMA = """
CREATE TABLE IF NOT EXISTS households (
    id TEXT PRIMARY KEY,
    config TEXT NOT NULL,
    profile TEXT NOT NULL,
    state TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS requests (
    household_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    PRIMARY KEY (household_id, request_id)
);
CREATE TABLE IF NOT EXISTS inbox (
    position INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL UNIQUE,
    household_id TEXT NOT NULL,
    recipient TEXT NOT NULL,
    template TEXT NOT NULL,
    at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS inbox_by_recipient ON inbox (household_id, recipient);
CREATE TABLE IF NOT EXISTS outbox (
    position INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL UNIQUE,
    household_id TEXT NOT NULL,
    channel TEXT NOT NULL,
    role TEXT NOT NULL,
    recipient TEXT NOT NULL,
    template TEXT NOT NULL,
    round INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING', 'SENT', 'CANCELLED')),
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    sent_at TEXT
);
CREATE INDEX IF NOT EXISTS outbox_by_status ON outbox (household_id, status);
CREATE TABLE IF NOT EXISTS tokens (
    token TEXT PRIMARY KEY,
    household_id TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('owner', 'contact', 'member', 'family')),
    recipient TEXT NOT NULL,
    issued_at TEXT NOT NULL,
    revoked_at TEXT
);
CREATE INDEX IF NOT EXISTS tokens_by_household ON tokens (household_id, role);
"""


DEMO_SCHEMA = """
CREATE TABLE IF NOT EXISTS demo_sessions (
    id TEXT PRIMARY KEY, started_at TEXT NOT NULL, simulated_now TEXT NOT NULL, last_used TEXT NOT NULL
);
"""


class Store:
    """One connection guarded by a lock. Other processes are kept out by SQLite itself."""

    def __init__(self, path: str | Path, *, disposable: bool = False, create: bool = False) -> None:
        """Opens an existing file. A new one is made only with `create`, and never over another.

        `disposable` is for the try-it page: faster, and a power cut may lose the last seconds.
        """
        self.path = str(path)
        self.in_memory = self.path == ":memory:"
        self._one_process = self.in_memory or disposable
        self._lock = threading.RLock()
        target = Path(path).absolute()
        if self.in_memory:
            create = True
        elif create:
            try:
                target.open("xb").close()
            except OSError as exc:
                raise IncompatibleDatabase("A new database needs a path where no file exists yet.") from exc
        else:
            check_existing(target)
        self._db = sqlite3.connect(
            # "rw" and not "rwc": a file that disappeared must not come back empty.
            ":memory:" if self.in_memory else target.as_uri() + "?mode=rw",
            uri=not self.in_memory, timeout=30, isolation_level=None, check_same_thread=False,
        )
        try:
            self._db.execute(f"PRAGMA synchronous = {'NORMAL' if disposable else 'FULL'}")
            if create:
                script = SCHEMA + ledger.SCHEMA + (DEMO_SCHEMA if disposable else ledger.APPEND_ONLY_TRIGGERS)
                self._db.executescript(f"BEGIN IMMEDIATE; {script} PRAGMA user_version = {FORMAT}; COMMIT;")
                if disposable:
                    # After the tables, so that the version is in the main file from the start.
                    self._db.execute("PRAGMA journal_mode = WAL")
            self._db.execute(ledger.INDEX)
        except BaseException:
            self._db.close()
            raise

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Everything inside is saved together or not at all."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
                self._db.execute("COMMIT")  # can fail too, for example while another process reads
            except BaseException:
                if self._db.in_transaction:  # after some errors SQLite has rolled back by itself
                    self._db.execute("ROLLBACK")
                raise

    @contextmanager
    def reading(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            yield self._db

    @contextmanager
    def dispatch_lock(self) -> Iterator[None]:
        """Let one process deliver at a time.

        This is a lock on a second SQLite file. The operating system drops it when the
        process dies, so a crash never leaves a stale lock behind.

        Only the web server delivers in the try-it page's file, so a lock in memory is enough
        there. A visitor's skip can deliver a hundred times.
        """
        if self._one_process:
            with self._lock:
                yield
            return
        gate = sqlite3.connect(self.path + ".dispatch.sqlite", timeout=60, isolation_level=None)
        try:
            gate.execute("BEGIN EXCLUSIVE")
            yield
        finally:
            gate.close()

    def close(self) -> None:
        with self._lock:
            self._db.close()
