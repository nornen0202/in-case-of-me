"""An append-only event ledger in which every row carries the hash of the row before it.

What the chain shows: if a past row is edited, removed or reordered, `verify` fails at
that point. What it cannot show: rows cut off the end, or a full rewrite by someone who
recomputes every hash. For those, compare `head` with a copy kept somewhere else, such
as an earlier Sprite checkpoint.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Any

GENESIS = "0" * 64

SCHEMA = """
CREATE TABLE IF NOT EXISTS ledger (
    household_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    at TEXT NOT NULL,
    kind TEXT NOT NULL,
    data TEXT NOT NULL,
    prev_hash TEXT NOT NULL,
    hash TEXT NOT NULL,
    PRIMARY KEY (household_id, seq)
);
"""

# Finds the last row of a kind. Only for speed, so files made before it get it when they are opened.
INDEX = "CREATE INDEX IF NOT EXISTS ledger_by_kind ON ledger (household_id, kind, seq);"

# Guards against accidents in our own code. Anyone with the file can drop a trigger;
# that is what the hash chain is for.
APPEND_ONLY_TRIGGERS = """
CREATE TRIGGER IF NOT EXISTS ledger_no_update BEFORE UPDATE ON ledger
BEGIN SELECT RAISE(ABORT, 'the ledger is append-only'); END;
CREATE TRIGGER IF NOT EXISTS ledger_no_delete BEFORE DELETE ON ledger
BEGIN SELECT RAISE(ABORT, 'the ledger is append-only'); END;
"""


@dataclass(frozen=True)
class Entry:
    seq: int
    at: str
    kind: str
    data: dict[str, Any]
    prev_hash: str
    hash: str


@dataclass(frozen=True)
class Verification:
    ok: bool
    entries: int
    head: str
    broken_at: int | None = None


def append(
    db: sqlite3.Connection, household_id: str, at: datetime, kind: str, data: dict[str, Any]
) -> str:
    """Add one row. Call inside the transaction that makes the change being recorded."""
    last = db.execute(
        "SELECT seq, hash FROM ledger WHERE household_id = ? ORDER BY seq DESC LIMIT 1",
        (household_id,),
    ).fetchone()
    seq, prev_hash = (last[0] + 1, last[1]) if last else (1, GENESIS)
    text = json.dumps(data, sort_keys=True, separators=(",", ":"))
    digest = _digest(household_id, seq, at.isoformat(), kind, text, prev_hash)
    db.execute(
        "INSERT INTO ledger VALUES (?, ?, ?, ?, ?, ?, ?)",
        (household_id, seq, at.isoformat(), kind, text, prev_hash, digest),
    )
    return digest


def entries(db: sqlite3.Connection, household_id: str) -> list[Entry]:
    rows = db.execute(
        "SELECT seq, at, kind, data, prev_hash, hash FROM ledger WHERE household_id = ? ORDER BY seq",
        (household_id,),
    )
    return [Entry(r[0], r[1], r[2], json.loads(r[3]), r[4], r[5]) for r in rows]


def verify(db: sqlite3.Connection, household_id: str) -> Verification:
    prev_hash, count = GENESIS, 0
    rows = db.execute(
        "SELECT seq, at, kind, data, prev_hash, hash FROM ledger WHERE household_id = ? ORDER BY seq",
        (household_id,),
    )
    for seq, at, kind, text, stored_prev, stored_hash in rows:
        expected = _digest(household_id, seq, at, kind, text, prev_hash)
        if seq != count + 1 or stored_prev != prev_hash or stored_hash != expected:
            return Verification(False, count, prev_hash, broken_at=seq)
        prev_hash, count = stored_hash, count + 1
    return Verification(True, count, prev_hash)


def _digest(household_id: str, seq: int, at: str, kind: str, text: str, prev_hash: str) -> str:
    payload = json.dumps([household_id, seq, at, kind, text, prev_hash], separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()
