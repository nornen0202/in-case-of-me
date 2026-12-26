"""SQLite storage shared by the engine and the outbox."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from core import ledger
from core.compat import PUBLISHED, IncompatibleDatabase, open_existing, require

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
CREATE TABLE IF NOT EXISTS demo_messages (
    position INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL UNIQUE,
    session_id TEXT NOT NULL,
    at TEXT NOT NULL,
    channel TEXT NOT NULL,
    recipient TEXT NOT NULL,
    template TEXT NOT NULL,
    subject TEXT NOT NULL,
    body TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS demo_messages_by_session ON demo_messages (session_id);
"""


class Store:
    """One connection guarded by a lock. Other processes are kept out by SQLite itself."""

    def __init__(self, path: str | Path, *, disposable: bool = False, create: bool = False) -> None:
        """기존 DB는 검사 후에만 연다. 새 파일은 명시적 생성에만 허용한다."""
        self.path = str(path)
        self.in_memory = self.path == ":memory:"
        published = not self.in_memory and Path(path).parent.name.casefold() == PUBLISHED
        self.converted = published and not disposable
        require(not (published and create))
        self._lock = threading.RLock()
        script = SCHEMA + ledger.SCHEMA + (DEMO_SCHEMA if disposable else ledger.APPEND_ONLY_TRIGGERS)
        if not self.in_memory and not create:
            self._db = open_existing(Path(path), script, disposable)
            return
        if not self.in_memory:
            # 파일이 사라진 경로를 SQLite가 자동으로 다시 만드는 것을 막는다.
            target = Path(path).absolute()
            try:
                for suffix in ("-wal", "-shm", "-journal"):
                    sidecar = Path(str(target) + suffix)
                    if sidecar.exists() or sidecar.is_symlink():
                        raise IncompatibleDatabase("기존 SQLite 부속 파일이 있습니다.")
                with target.open("xb"):
                    pass
            except OSError as exc:
                raise IncompatibleDatabase("전용 빈 경로에서만 새 DB를 만들 수 있습니다.") from exc
            uri = target.as_uri() + "?mode=rw"
        else:
            uri = ":memory:"
        self._db = sqlite3.connect(uri, uri=not self.in_memory, timeout=30,
                                   isolation_level=None, check_same_thread=False)
        try:
            if disposable:
                self._db.execute("PRAGMA journal_mode = WAL")
                self._db.execute("PRAGMA synchronous = NORMAL")
            else:
                self._db.execute("PRAGMA synchronous = FULL")
            self._db.executescript(f"BEGIN IMMEDIATE; {script} COMMIT;")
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
