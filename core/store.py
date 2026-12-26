"""SQLite storage shared by the engine and the outbox."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from core import ledger

SCHEMA = """
CREATE TABLE IF NOT EXISTS households (
    id TEXT PRIMARY KEY,
    config TEXT NOT NULL,
    profile TEXT NOT NULL,
    state TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS outbox (
    position INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL UNIQUE,
    household_id TEXT NOT NULL,
    channel TEXT NOT NULL,
    role TEXT NOT NULL,
    recipient TEXT NOT NULL,
    template TEXT NOT NULL,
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
    role TEXT NOT NULL CHECK (role IN ('owner', 'contact', 'family')),
    recipient TEXT NOT NULL,
    issued_at TEXT NOT NULL,
    revoked_at TEXT
);
CREATE INDEX IF NOT EXISTS tokens_by_household ON tokens (household_id, role);
"""


class Store:
    """One connection guarded by a lock. Other processes are kept out by SQLite itself."""

    def __init__(self, path: str | Path, *, disposable: bool = False) -> None:
        """`disposable` is for demo sessions: rows may be deleted, and a power cut may lose
        the last few seconds. The real household never uses it.
        """
        self.path = str(path)
        self.in_memory = self.path == ":memory:"
        if not self.in_memory:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(
            self.path, timeout=30, isolation_level=None, check_same_thread=False
        )
        if disposable:
            self._db.execute("PRAGMA journal_mode = WAL")
            self._db.execute("PRAGMA synchronous = NORMAL")
        else:
            self._db.execute("PRAGMA synchronous = FULL")
        triggers = "" if disposable else ledger.APPEND_ONLY_TRIGGERS
        self._db.executescript(f"BEGIN IMMEDIATE; {SCHEMA} {ledger.SCHEMA} {triggers} COMMIT;")

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Everything inside is saved together or not at all."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    @contextmanager
    def reading(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            yield self._db

    @contextmanager
    def dispatch_lock(self) -> Iterator[None]:
        """Let one process deliver at a time.

        This is a lock on a second SQLite file. The operating system drops it when the
        process dies, so a crash never leaves a stale lock behind.
        """
        if self.in_memory:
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
