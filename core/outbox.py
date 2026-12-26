"""Delivers messages that the engine has queued.

Each row goes PENDING -> SENT (or CANCELLED, if events overtook it). A process can die
between the delivery and the write that records it. The row is then still PENDING and is
delivered again on the next run, with the same idempotency key. That gives:

* a sink that accepts an idempotency key: the recipient gets the message exactly once,
  because the sink drops the repeat;
* a sink that does not: at least once. After a crash in that gap, the recipient can get
  the same message twice. It is never lost.

No code on our side can turn the second case into the first.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Protocol

from core import ledger
from core.clock import Clock
from core.store import Store


@dataclass(frozen=True)
class Outgoing:
    key: str
    household_id: str
    channel: str
    role: str
    recipient: str
    template: str


class Sink(Protocol):
    # True only if the receiving service itself drops repeats of the same key.
    accepts_idempotency_key: bool

    def deliver(self, message: Outgoing) -> None:
        """Return only when the service has accepted the message. Raise otherwise."""


@dataclass(frozen=True)
class DispatchReport:
    sent: int
    failed: int


class Dispatcher:
    def __init__(
        self,
        store: Store,
        clock: Clock,
        sinks: Mapping[str, Sink],
        *,
        crash_hook: Callable[[str, str], None] | None = None,
    ) -> None:
        """`crash_hook(point, key)` is for tests. It is called at each place a crash matters."""
        self.store = store
        self.clock = clock
        self.sinks = sinks
        self._reached = crash_hook or (lambda point, key: None)

    def run_once(self, household_id: str) -> DispatchReport:
        """Try every waiting message once, oldest first."""
        sent = failed = 0
        with self.store.dispatch_lock():
            for message in self._pending(household_id):
                if not self._still_pending(message.key):
                    continue  # an event cancelled it while we were sending the others
                self._reached("before_delivery", message.key)
                try:
                    sink = self.sinks.get(message.channel)
                    if sink is None:
                        raise LookupError(f"no sink configured for channel {message.channel!r}")
                    sink.deliver(message)
                except Exception as error:
                    self._record_failure(message, error)
                    failed += 1
                    continue
                self._reached("after_delivery", message.key)
                self._record_sent(message)
                self._reached("after_record", message.key)
                sent += 1
        return DispatchReport(sent, failed)

    def _pending(self, household_id: str) -> list[Outgoing]:
        with self.store.reading() as db:
            rows = db.execute(
                "SELECT key, household_id, channel, role, recipient, template FROM outbox"
                " WHERE household_id = ? AND status = 'PENDING' ORDER BY position",
                (household_id,),
            ).fetchall()
        return [Outgoing(*row) for row in rows]

    def _still_pending(self, key: str) -> bool:
        with self.store.reading() as db:
            row = db.execute("SELECT status FROM outbox WHERE key = ?", (key,)).fetchone()
        return row is not None and row[0] == "PENDING"

    def _record_sent(self, message: Outgoing) -> None:
        now = self.clock.now()
        with self.store.transaction() as db:
            # Also when the row was cancelled meanwhile: it did go out, so say so.
            db.execute(
                "UPDATE outbox SET status = 'SENT', sent_at = ?, attempts = attempts + 1,"
                " last_error = NULL WHERE key = ?",
                (now.isoformat(), message.key),
            )
            ledger.append(db, message.household_id, now, "Delivered", {"key": message.key})

    def _record_failure(self, message: Outgoing, error: Exception) -> None:
        with self.store.transaction() as db:
            # The type only. An error text can contain an address or a link with a token.
            db.execute(
                "UPDATE outbox SET attempts = attempts + 1, last_error = ? WHERE key = ?",
                (type(error).__name__, message.key),
            )
