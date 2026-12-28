"""What the public proof page may say about the household on the real clock.

Ledger rows go out through an allow list. Whatever is not named here, such as names, links,
message keys and the household's id, stays on the disk.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, replace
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
    "Delivered": "Delivered",
    "DeliveryHold": "Time looked wrong during a delivery, so everything started again",
    anchor.STARTED: "Began to keep a copy of the ledger\u2019s end outside",
    anchor.HELD: "The disk did not fit the copy outside, so everything started again",
    anchor.REALIGNED: "The disk did not fit the copy outside; both said the binder is open",
}
# The kinds of letters, by template.
LETTERS = {
    "owner_check_in": "the weekly question to the owner", "owner_alert": "an alert to the owner",
    "contact_confirm_request": "the question to the contact", "family_release": "the link to the family",
    "false_alarm": "the news that the owner is all right",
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


def public_rows(entries: Iterable[Entry]) -> list[Row]:
    """A whole ledger, oldest first. Letters are counted from the start of each run of alerts."""
    rows: list[Row] = []
    sent: Counter[tuple[object, str]] = Counter()
    missed = 0
    for entry in entries:
        row = public_row(entry)
        if entry.kind == "Tick" and not row.reason and (letters := _letters(entry)):
            sent.update((entry.data.get("episode"), letter) for letter in letters)
            done = " and ".join(_sending(letter, sent[entry.data.get("episode"), letter]) for letter in letters)
            row = replace(row, words=done[0].upper() + done[1:])
        if row.missed is not None:
            row, missed = replace(row, missed=row.missed if row.missed != missed else None), row.missed
        rows.append(row)
    return rows


def _letters(entry: Entry) -> list[str]:
    """What this row sent, by kind. Whom it went to and its key stay out."""
    actions = [a for a in entry.data.get("actions", ()) if isinstance(a, dict) and a.get("type") == "Notify"]
    return [t for t in dict.fromkeys(a.get("template") for a in actions) if t in LETTERS]


def _sending(letter: str, number: int) -> str:
    if letter == "owner_alert":
        return f"sent alert {number} to the owner"
    if letter == "contact_confirm_request":
        return "asked the contact to confirm" if number == 1 else f"reminded the contact, time {number - 1}"
    return f"sent {LETTERS[letter]}"


def public_row(entry: Entry) -> Row:
    data = entry.data
    kind = entry.kind if entry.kind in KINDS else "Other"
    phase = data.get("phase")
    number = lambda name: data[name] if isinstance(data.get(name), int) else None
    actions = [a for a in data.get("actions", ()) if isinstance(a, dict)]
    reasons = (a.get("reason") for a in actions if a.get("type") == "Held")
    reason = next((r for r in reasons if r in HOLD_REASONS), None)
    words = KINDS.get(kind, "Something else")
    if kind == "Tick" and reason:
        words = "Time looked wrong, so everything started again"
    elif kind == "Delivered" and data.get("template") in LETTERS:
        words = f"Delivered: {LETTERS[data['template']]}"
    return Row(
        entry.seq, datetime.fromisoformat(entry.at), kind, words,
        phase if phase in Phase.__members__ else None, number("round"), number("missed"),
        reason, number("epoch"), entry.hash[:8],
        kind == anchor.HELD and entry.at.startswith(OUR_RESTORE),
    )


# As recorded in eval/results and docs/PROTOCOL.md. tests/test_proof.py compares them.
MEASURED = {
    "schedules": 1000, "restores": 2741, "against_the_rules": 0, "shown_while_closed": 0, "duplicates": 0,
    "known_limit": 1, "other_seeds": {"visits": 468, "with_visits": 7, "seeds": 11, "days": 128},
    "without_shown": 1758, "without_released": 1,
    "answerable": 20, "correct": 16, "wrong": 1, "wrongly_refused": 3, "unanswerable": 6, "refused": 6,
    "short_answer_misses_a_fact": 6,
}
