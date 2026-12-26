"""The one way to a binder's documents, for the family's link and for the try-it page."""

from __future__ import annotations

from core.engine import Engine


def may_read(engine: Engine, household_id: str) -> tuple[bool, str]:
    """Asked at every request. True only if the binder is open and the anchor fits.

    The second value is how the anchor stands after that, as `Engine.catch_up` says it.
    """
    shown, _ = engine.family_may_read(household_id)
    if shown:
        return True, "same"
    if (outside := engine.catch_up(household_id)) == "same":
        # Open on both sides after a restore: the ledger is in step again, so look once more.
        # If the first look has closed the binder instead, this one says no.
        shown, _ = engine.family_may_read(household_id)
    return shown, outside
