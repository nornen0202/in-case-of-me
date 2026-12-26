"""Runs scheduled ticks on a simulated clock without a database write for each one.

A tick that causes no action changes only `last_tick_at`. `Replay` applies the same
`step` for every tick, keeps such changes in memory and saves them before anything else
touches the household. The try-it page and the simulator use it to pass months quickly.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta

from core import machine
from core.engine import Engine
from core.machine import Tick


class Replay:
    def __init__(self, engine: Engine, household_id: str) -> None:
        self.engine, self.household_id = engine, household_id
        self.reload()

    def reload(self) -> None:
        """Read the state again after something else, such as a delivery, changed it."""
        if getattr(self, "_unsaved", False):
            raise RuntimeError("save() first, or the quiet ticks are lost")
        self.config, self.state = self.engine.load(self.household_id)
        self._unsaved = False

    def save(self) -> None:
        if self._unsaved:
            self.engine.save_quiet_ticks(self.household_id, self.state)
            self._unsaved = False

    def handle(self, *events: machine.Event) -> list[machine.Action]:
        if events == (Tick(),) and self.engine.anchor_still_fits(self.household_id):
            state, actions = machine.step(self.config, self.state, Tick(), self.engine.clock.now())
            if not actions:
                self.state, self._unsaved = state, True
                return []
        self.save()
        self.state, actions = self.engine.handle(self.household_id, *events)
        return actions

    def tick_until(self, target: datetime, after_actions: Callable[[], None]) -> None:
        """Move a SimulatedClock to `target`, ticking on schedule along the way."""
        clock = self.engine.clock
        while (due := self.state.last_tick_at + self.config.tick_interval) <= target:
            clock.advance(max(due - clock.now(), timedelta(0)))
            if self.handle(Tick()):
                after_actions()
                self.reload()
        clock.advance(target - clock.now())
        self.save()
