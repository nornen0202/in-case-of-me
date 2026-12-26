"""The one way to a binder's documents, for the family's link and for the try-it page."""

from __future__ import annotations

from core.engine import Engine


def may_read(engine: Engine, household_id: str) -> bool:
    """Asked at every request. True only if the binder is open and the anchor fits."""
    shown, _ = engine.family_may_read(household_id)
    if not shown and engine.catch_up(household_id) == "same":
        # Open on both sides after a restore: the ledger is in step again, so look once more.
        # If the first look has closed the binder instead, this one says no.
        shown, _ = engine.family_may_read(household_id)
    return shown
