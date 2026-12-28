"""A copy of the ledger's end, kept outside the Sprite, that a restore cannot take back.

Everything on the disk goes back together when a checkpoint is restored, so nothing on the
disk can tell. `Anchor` is one small record somewhere else: how far the ledger had got.
`compare` says what the difference between the two means. `core.engine` acts on it:

* a step towards opening the binder is saved only after the anchor has moved to it,
* everything else is saved first, and the anchor catches up as soon as it can,
* a ledger that is behind the anchor, or tells another story, was restored: hold, and close
  the binder if it is open.

Each hold for this reason starts a new epoch, so the rows after it can use numbers again
that the lost rows had. The epoch is read from the ledger itself.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from enum import Enum
from typing import Protocol

STARTED, HELD = "AnchorStarted", "AnchorHold"  # rows that carry an epoch
REALIGNED = "AnchorRealigned"  # so does this one. Only in older ledgers: a mismatch then left an open binder open


@dataclass(frozen=True)
class Anchor:
    epoch: int
    seq: int
    hash: str
    phase: str
    at: str


class AnchorUnavailable(RuntimeError):
    """Not reached, or no reply. After a failed write the anchor may have moved all the same."""


class Anchors(Protocol):
    def read(self, household_id: str) -> Anchor | None:
        """The anchor, or None if there is none. It may lag behind the last write, never lead it."""

    def write(self, household_id: str, anchor: Anchor) -> None:
        """Return only when the anchor is stored."""


class Finding(Enum):
    FIRST = "first"  # neither side has ever used an anchor
    SAME = "same"
    BEHIND = "behind"  # the anchor has to catch up
    MISMATCH = "mismatch"


def epoch_of(db: sqlite3.Connection, household_id: str) -> int:
    """0 if this ledger was never anchored."""
    # Asked in this form, SQLite looks each kind up in `ledger_by_kind` and does not walk the ledger.
    last = "ifnull((SELECT max(seq) FROM ledger WHERE household_id = ?1 AND kind = ?{}), 0)"
    row = db.execute(
        f"SELECT data FROM ledger WHERE household_id = ?1 AND seq = max({', '.join(map(last.format, (2, 3, 4)))})",
        (household_id, STARTED, HELD, REALIGNED),
    ).fetchone()
    return json.loads(row[0])["epoch"] if row else 0


def end_of(db: sqlite3.Connection, household_id: str, phase: str) -> Anchor:
    """The anchor that would match this ledger as it is now."""
    seq, digest, at = db.execute(
        "SELECT seq, hash, at FROM ledger WHERE household_id = ? ORDER BY seq DESC LIMIT 1", (household_id,)
    ).fetchone()
    return Anchor(epoch_of(db, household_id), seq, digest, phase, at)


def compare(db: sqlite3.Connection, household_id: str, anchor: Anchor | None) -> Finding:
    epoch = epoch_of(db, household_id)
    if anchor is None:
        return Finding.MISMATCH if epoch else Finding.FIRST
    if epoch != anchor.epoch:
        return Finding.BEHIND if epoch > anchor.epoch else Finding.MISMATCH
    row = db.execute(
        "SELECT hash, seq = (SELECT max(seq) FROM ledger WHERE household_id = ?1)"
        " FROM ledger WHERE household_id = ?1 AND seq = ?2",
        (household_id, anchor.seq),
    ).fetchone()
    if row is None or row[0] != anchor.hash:
        return Finding.MISMATCH
    return Finding.SAME if row[1] else Finding.BEHIND
