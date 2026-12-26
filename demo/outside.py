"""The try-it page's stand-in for Pinecone, and the disk that a visitor can turn back.

A restored Sprite gets its whole disk back, and the anchor in Pinecone stays as it is. Here
both are in one database file. So "the disk" means the rows that belong to a session in the
tables of the app, and the anchor is in a table that a restore leaves alone. The engine sees
no difference: it gets the same `Anchors` interface and runs the same code. Nothing is called.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import astuple

from core.anchor import Anchor
from core.store import Store

SCHEMA = (
    "CREATE TABLE IF NOT EXISTS demo_outside ("
    " id TEXT PRIMARY KEY, epoch INTEGER NOT NULL, seq INTEGER NOT NULL, hash TEXT NOT NULL,"
    " phase TEXT NOT NULL, at TEXT NOT NULL)",
    # `prevented` says what would have happened without the copy outside, once it made a difference.
    "CREATE TABLE IF NOT EXISTS demo_checkpoints ("
    " id TEXT PRIMARY KEY, saved_at TEXT NOT NULL, phase TEXT NOT NULL, prevented TEXT, disk TEXT NOT NULL)",
)
DISK = {"households": "id", "ledger": "household_id", "outbox": "household_id",
        "tokens": "household_id", "requests": "household_id", "inbox": "household_id"}


class OutsideTable:
    """`core.anchor.Anchors` in a table. The engine calls it inside its own transaction."""

    def __init__(self, store: Store) -> None:
        self._store = store

    def read(self, household_id: str) -> Anchor | None:
        with self._store.reading() as db:
            row = db.execute(
                "SELECT epoch, seq, hash, phase, at FROM demo_outside WHERE id = ?", (household_id,)
            ).fetchone()
        return Anchor(*row) if row else None

    def write(self, household_id: str, anchor: Anchor) -> None:
        with self._store.reading() as db:
            db.execute("INSERT OR REPLACE INTO demo_outside VALUES (?, ?, ?, ?, ?, ?)", (household_id, *astuple(anchor)))


def copy_disk(db: sqlite3.Connection, session_id: str) -> str:
    return json.dumps({
        table: db.execute(f"SELECT * FROM {table} WHERE {key} = ? ORDER BY rowid", (session_id,)).fetchall()
        for table, key in DISK.items()
    })


def put_back(db: sqlite3.Connection, session_id: str, disk: str) -> None:
    clear_disk(db, session_id)
    for table, rows in json.loads(disk).items():
        for row in rows:
            db.execute(f"INSERT INTO {table} VALUES ({', '.join('?' * len(row))})", row)


def clear_disk(db: sqlite3.Connection, session_id: str) -> None:
    for table, key in DISK.items():
        db.execute(f"DELETE FROM {table} WHERE {key} = ?", (session_id,))
