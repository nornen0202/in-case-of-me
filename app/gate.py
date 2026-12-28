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
        # The first look may have failed to reach the anchor, so look once more. If it found a
        # mismatch, it has closed the binder, and this one says no.
        shown, _ = engine.family_may_read(household_id)
    return shown, outside
