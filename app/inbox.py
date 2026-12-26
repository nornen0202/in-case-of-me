"""The inbox on each person's page: the only place where messages are delivered."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from app.messages import render
from core.engine import Profile
from core.store import Store


@dataclass(frozen=True)
class Letter:
    at: datetime
    template: str
    subject: str
    body: str


def letters(store: Store, household_id: str, recipient: str, profile: Profile, limit: int = 20) -> list[Letter]:
    """Newest first."""
    with store.reading() as db:
        rows = db.execute(
            "SELECT at, template FROM inbox WHERE household_id = ? AND recipient = ?"
            " ORDER BY position DESC LIMIT ?",
            (household_id, recipient, limit),
        ).fetchall()
    found = []
    for at, template in rows:
        text = render(template, recipient, profile)
        found.append(Letter(datetime.fromisoformat(at), template, text.subject, text.body))
    return found
