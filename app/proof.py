"""What the public proof page may say about the household on the real clock.

Ledger rows go out through an allow list. Whatever is not named here, such as names, links,
message keys and the household's id, stays on the disk.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from core import anchor
from core.ledger import Entry
from core.machine import Phase

KINDS = {
    "Enrolled": "The household was set up",
    "Tick": "Looked at the time",
    "OwnerCheckIn": "The owner pressed \u201cI\u2019m here\u201d",
    "ContactConfirm": "The contact said the owner cannot answer",
    "ContactDeny": "The contact said the owner is fine",
    "Delivered": "A message was put in an inbox",
    "DeliveryHold": "Time looked wrong during a delivery, so everything started again",
    anchor.STARTED: "Began to keep a copy of the ledger\u2019s end outside",
    anchor.HELD: "The disk did not fit the copy outside, so everything started again",
    anchor.REALIGNED: "The disk did not fit the copy outside; both said the binder is open",
}
# What a tick did, by the stage it led to. A tick that did nothing gets no row.
TICKS = {
    "ACTIVE": "A new week began, with a new question to the owner", "ALERTING": "Alerted the owner",
    "AWAITING_CONFIRMATION": "Asked the contact, or reminded someone",
}
HOLD_REASONS = {"anchor mismatch", "the clock went back", "ticks are missing"}
# The restore we did on purpose (docs/platform-verification.md, V9).
OUR_RESTORE = "2026-12-26T22:00"


@dataclass(frozen=True)
class Row:
    seq: int
    at: datetime
    kind: str
    words: str
    phase: str | None
    round: int | None
    missed: int | None
    reason: str | None
    epoch: int | None
    hash: str
    our_restore: bool


def public_row(entry: Entry) -> Row:
    data = entry.data
    kind = entry.kind if entry.kind in KINDS else "Other"
    phase = data.get("phase")
    number = lambda name: data[name] if isinstance(data.get(name), int) else None
    actions = [a for a in data.get("actions", ()) if isinstance(a, dict)]
    reasons = (a.get("reason") for a in actions if a.get("type") == "Held")
    reason = next((r for r in reasons if r in HOLD_REASONS), None)
    words = KINDS.get(kind, "Something else")
    if kind == "Tick":
        words = "Time looked wrong, so everything started again" if reason else TICKS.get(phase, words)
    return Row(
        entry.seq, datetime.fromisoformat(entry.at), kind, words,
        phase if phase in Phase.__members__ else None, number("round"), number("missed"),
        reason, number("epoch"), entry.hash[:8],
        kind == anchor.HELD and entry.at.startswith(OUR_RESTORE),
    )


# As recorded in eval/results and docs/PROTOCOL.md. tests/test_proof.py compares them.
MEASURED = {
    "schedules": 1000, "restores": 2741, "against_the_rules": 0, "shown_while_closed": 0, "duplicates": 0,
    "known_limit": 1, "without_shown": 1758, "without_released": 1,
    "answerable": 20, "correct": 16, "wrong": 1, "wrongly_refused": 3, "unanswerable": 6, "refused": 6,
}
