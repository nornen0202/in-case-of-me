"""What the last wake-up did, for the public page (written by `app.manage tick`).

A small file next to the database and not part of it, because nothing depends on it. It holds
no names, links or addresses.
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
    "not used": "no copy outside this computer",
}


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
        content = json.dumps(vars(self.read()) | parts, indent=1)
        new = self.path.with_suffix(".new")
        new.write_text(content, encoding="utf-8")
        os.replace(new, self.path)
