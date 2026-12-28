"""What the last wake-ups did, for the public pages (written by `app.manage tick`).

Small files next to the database and not part of it, because nothing depends on them. They
hold no names, links or addresses.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

ANCHOR_TEXT = {
    "same": "the copy outside this computer says the same",
    "behind": "the copy outside this computer could not be updated, so it is tried again next time",
    "unreadable": "the copy outside this computer could not be read, so it is tried again next time",
    "mismatch": "the copy outside this computer does not match, so everything starts again next time",
    "not connected": "the connection to the copy outside this computer is missing, so nothing moves on until it is back",
    "not used": "no copy outside this computer",
}
RECHECKS = "rechecks.jsonl"
KEEP_WAKE_UPS = 48
KEEP_DAYS = 30


@dataclass(frozen=True)
class Record:
    """`run`: at, ledger_row, anchor. `recheck`: date, answers (by the button's id)."""

    run: dict[str, Any] = field(default_factory=dict)
    recheck: dict[str, Any] = field(default_factory=dict)

    @property
    def woke_at(self) -> datetime:
        return datetime.fromisoformat(self.run["at"])

    @property
    def anchor_text(self) -> str:
        return ANCHOR_TEXT[self.run["anchor"]]


class RecordFile:
    def __init__(self, folder: Path) -> None:
        self.path = folder / "last-run.json"

    def read(self) -> Record:
        try:
            return Record(**json.loads(self.path.read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError):
            return Record()

    def update(self, **parts: dict[str, Any]) -> None:
        self._write(self.path, vars(self.read()) | parts)

    def add_wake_up(self, run: dict[str, Any]) -> None:
        """Keeps the last two days."""
        self._write(self._wake_ups, [*self.wake_ups(), run][-KEEP_WAKE_UPS:])

    def wake_ups(self) -> list[dict[str, Any]]:
        """Oldest first."""
        try:
            return list(json.loads(self._wake_ups.read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError):
            return []

    def rechecks(self) -> list[tuple[str, dict[str, dict]]]:
        """Newest day first. What was asked twice on a day counts as it came out the second time.

        A line that cannot be read, such as one that was cut off while it was written, is left out.
        """
        try:
            lines = (self.path.parent / RECHECKS).read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []
        days: dict[str, dict[str, dict]] = {}
        for line in lines[-2 * KEEP_DAYS :]:
            try:
                done = json.loads(line)
                date, answers = done["date"], done["answers"]
                datetime.fromisoformat(date)
                days[date] = days.get(date, {}) | {id: a for id, a in answers.items() if isinstance(a["result"], str)}
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
        return sorted(days.items(), reverse=True)[:KEEP_DAYS]

    @property
    def _wake_ups(self) -> Path:
        return self.path.with_name("wake-ups.json")

    def _write(self, path: Path, content: Any) -> None:
        new = path.with_suffix(".new")
        new.write_text(json.dumps(content, indent=1), encoding="utf-8")
        os.replace(new, path)
