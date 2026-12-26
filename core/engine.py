"""Connects the pure state machine to storage.

One event is one transaction: the ledger row, the new state, token changes and the
messages to send are saved together. Nothing is delivered here. After the commit,
`core.outbox.Dispatcher` delivers what is waiting, and can be run again after a crash.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import datetime, timedelta
from typing import Any

from core import anchor, ledger, machine
from core.anchor import Anchor, Anchors, AnchorUnavailable, Finding
from core.clock import Clock
from core.machine import Config, Event, Ignored, LedgerMismatch, Phase, State, Tick
from core.store import Store


@dataclass(frozen=True)
class Profile:
    """Names and addresses. The state machine never sees these."""

    owner_name: str
    contact_name: str
    family_names: dict[str, str] = field(default_factory=dict)
    # recipient id -> channel -> address
    addresses: dict[str, dict[str, str]] = field(default_factory=dict)


@dataclass(frozen=True)
class TokenInfo:
    token: str
    household_id: str
    role: str
    recipient: str


ANCHOR_NOT_REACHED = "the copy of the ledger outside could not be reached"


class UnknownHousehold(LookupError):
    pass


class Engine:
    def __init__(self, store: Store, clock: Clock, anchors: Anchors | None = None) -> None:
        """Without `anchors`, only a gap in time shows a restore.

        That is for ledgers that never had one. If this ledger was anchored before and the
        connection is missing now, it counts as an anchor that cannot be read.
        """
        self.store = store
        self.clock = clock
        self.anchors = anchors
        self._agreed: dict[str, Anchor] = {}  # what the anchor was when it last fitted this ledger
        self._missing: set[str] = set()  # held because the anchor was gone, so a new one is due
        self._decoded: tuple[str, str, Config, State] | None = None

    # --- Reading ---

    def load(self, household_id: str) -> tuple[Config, State]:
        with self.store.reading() as db:
            return self._load(db, household_id)

    def profile(self, household_id: str) -> Profile:
        with self.store.reading() as db:
            row = db.execute("SELECT profile FROM households WHERE id = ?", (household_id,)).fetchone()
        if row is None:
            raise UnknownHousehold(household_id)
        return Profile(**json.loads(row[0]))

    def household_ids(self) -> list[str]:
        with self.store.reading() as db:
            return [r[0] for r in db.execute("SELECT id FROM households ORDER BY id")]

    def find_token(self, token: str) -> TokenInfo | None:
        with self.store.reading() as db:
            row = db.execute(
                "SELECT token, household_id, role, recipient FROM tokens"
                " WHERE token = ? AND revoked_at IS NULL",
                (token,),
            ).fetchone()
        return TokenInfo(*row) if row else None

    def active_token(self, household_id: str, recipient: str, role: str | None = None) -> str | None:
        with self.store.reading() as db:
            row = db.execute(
                "SELECT token FROM tokens WHERE household_id = ? AND recipient = ? AND role = ?"
                " AND revoked_at IS NULL ORDER BY rowid DESC LIMIT 1",
                (household_id, recipient, role or recipient),
            ).fetchone()
        return row[0] if row else None

    # --- Writing ---

    def enrol(self, config: Config, profile: Profile) -> State:
        now = self.clock.now()
        state, actions = machine.start(config, now)
        with self.store.transaction() as db:
            db.execute(
                "INSERT INTO households VALUES (?, ?, ?, ?)",
                (config.household_id, _dump_config(config), json.dumps(asdict(profile)), _dump_state(state)),
            )
            for role in ("owner", "contact"):
                _issue_token(db, config.household_id, role, role, now)
            for family_id in config.family_ids:
                # Opens the member's inbox, not the binder. That needs a "family" token.
                _issue_token(db, config.household_id, "member", family_id, now)
            self._apply(db, config, "Enrolled", state, actions, now)
        return state

    def handle(
        self, household_id: str, *events: Event, request_id: str | None = None
    ) -> tuple[State, list[machine.Action]]:
        """Apply events that share one moment. The owner's answer is applied first.

        A web request passes its `request_id`. If that id was handled before, nothing
        changes: no new state and no ledger row.
        """
        with self.store.transaction() as db:
            # Read the clock while holding the lock, so events are timed in the order they are saved.
            now = self.clock.now()
            config, before = self._load(db, household_id)
            if request_id is not None:
                fresh = db.execute(
                    "INSERT OR IGNORE INTO requests VALUES (?, ?)", (household_id, request_id)
                ).rowcount
                if not fresh:
                    return before, []
            state, actions = machine.step_all(config, before, events, now)
            settled: list[machine.Action] = []
            ticking = Tick() in events
            if (ticking or _is_forward(before, state)) and self._needs_anchor(db, household_id):
                finding, outside = self._look_outside(db, household_id)
                if finding is Finding.MISMATCH:
                    before, settled = self._settle_mismatch(db, config, before, outside, now)
                    state, actions = machine.step_all(config, before, events, now)
                elif _is_forward(before, state):
                    if finding and self._save_with_anchor(db, config, events, state, actions, now):
                        return state, actions
                    # Not now. The next tick, or the contact's next press, tries again. Nothing
                    # remembers this one as a confirmation, and its form can be sent again.
                    db.execute(
                        "DELETE FROM requests WHERE household_id = ? AND request_id = ?", (household_id, request_id)
                    )
                    state = replace(before, last_seen_at=now, last_tick_at=now if ticking else before.last_tick_at)
                    actions = [] if ticking else [Ignored(ANCHOR_NOT_REACHED)]
            self._save(db, household_id, state)
            if actions or any(not isinstance(e, Tick) for e in events):
                # A tick that did nothing only moves `last_tick_at`. It gets no ledger row.
                self._apply(db, config, _kind(events), state, actions, now)
        return state, settled + actions

    def family_may_read(self, household_id: str) -> tuple[bool, list[machine.Action]]:
        """Asked each time a family member opens the binder: only while the anchor fits.

        If it cannot be read, nothing changes and nothing is shown. The second value is what
        a mismatch led to.
        """
        with self.store.transaction() as db:
            config, state = self._load(db, household_id)
            if state.phase is not Phase.RELEASED or not self._needs_anchor(db, household_id):
                return state.phase is Phase.RELEASED, []
            finding, outside = self._look_outside(db, household_id)
            if finding is Finding.MISMATCH:
                return False, self._settle_mismatch(db, config, state, outside, self.clock.now())[1]
            return finding is not None, []

    def _needs_anchor(self, db: sqlite3.Connection, household_id: str) -> bool:
        return self.anchors is not None or anchor.epoch_of(db, household_id) > 0

    def _look_outside(self, db: sqlite3.Connection, household_id: str) -> tuple[Finding | None, Anchor | None]:
        """What the anchor says about this ledger. None if it could not be read."""
        if self.anchors is None:
            return None, None
        try:
            outside = self.anchors.read(household_id)
        except AnchorUnavailable:
            return None, None
        finding = anchor.compare(db, household_id, outside)
        if outside and finding is not Finding.MISMATCH:
            self._agreed[household_id] = outside
        return finding, outside

    def _settle_mismatch(
        self, db: sqlite3.Connection, config: Config, state: State, outside: Anchor | None, now: datetime
    ) -> tuple[State, list[machine.Action]]:
        """The only place that acts on a mismatch, whoever found it. `catch_up` tells the anchor."""
        epoch = 1 + max(anchor.epoch_of(db, config.household_id), outside.epoch if outside else 0)
        if outside is None:
            self._missing.add(config.household_id)
        if state.phase is Phase.RELEASED and outside and outside.phase == Phase.RELEASED:
            # Open here and open there: nobody took it back, so the family keeps it.
            ledger.append(db, config.household_id, now, anchor.REALIGNED, {"epoch": epoch})
            return state, []
        state, actions = machine.step(config, state, LedgerMismatch(), now)
        self._save(db, config.household_id, state)
        self._apply(db, config, anchor.HELD, state, actions, now, {"epoch": epoch})
        return state, actions

    def _save_with_anchor(
        self, db: sqlite3.Connection, config: Config, events: tuple[Event, ...], state: State,
        actions: list[machine.Action], now: datetime,
    ) -> bool:
        """Save a step towards opening the binder, but only if the anchor moves first."""
        db.execute("SAVEPOINT step_forward")
        try:
            self._save(db, config.household_id, state)
            self._apply(db, config, _kind(events), state, actions, now)
            self._move_anchor(db, config.household_id, state, now)
        except AnchorUnavailable:
            db.execute("ROLLBACK TO step_forward")
            return False
        finally:
            db.execute("RELEASE step_forward")
        return True

    def _move_anchor(self, db: sqlite3.Connection, household_id: str, state: State, now: datetime) -> None:
        if not anchor.epoch_of(db, household_id):
            ledger.append(db, household_id, now, anchor.STARTED, {"epoch": 1})
        end = anchor.end_of(db, household_id, state.phase.value)
        self.anchors.write(household_id, end)
        self._agreed[household_id] = end
        self._missing.discard(household_id)

    def catch_up(self, household_id: str) -> str:
        """Bring the anchor to the end of the ledger, after everything else is saved.

        Returns "same", or what is in the way: "unreadable", "behind" (it could not be
        written), "not connected" or "mismatch". "not used" if this ledger never had an anchor
        and there is no connection. A mismatch is left alone. Writing over it would destroy the
        evidence that the next tick needs.
        """
        with self.store.transaction() as db:
            _, state = self._load(db, household_id)
            if self.anchors is None:
                return "not connected" if self._needs_anchor(db, household_id) else "not used"
            if self._agreed.get(household_id) == anchor.end_of(db, household_id, state.phase.value):
                return Finding.SAME.value
            finding, outside = self._look_outside(db, household_id)
            if finding is None:
                return "unreadable"
            replaces_missing = outside is None and household_id in self._missing
            if finding is Finding.SAME or (finding is Finding.MISMATCH and not replaces_missing):
                return finding.value
            db.execute("SAVEPOINT catch_up")
            try:
                self._move_anchor(db, household_id, state, self.clock.now())
            except AnchorUnavailable:
                db.execute("ROLLBACK TO catch_up")
                return Finding.BEHIND.value
            finally:
                db.execute("RELEASE catch_up")
        return Finding.SAME.value

    def anchor_still_fits(self, household_id: str) -> bool:
        """Whether a tick would find the anchor as it was last seen. Used by `core.replay`."""
        try:
            return not self.anchors or self.anchors.read(household_id) == self._agreed.get(household_id, ())
        except AnchorUnavailable:
            return False

    def record_delivery(self, household_id: str, key: str) -> State:
        """Mark a message as sent and let the state machine know, in one transaction."""
        with self.store.transaction() as db:
            now = self.clock.now()
            config, before = self._load(db, household_id)
            template, round_ = db.execute(
                "SELECT template, round FROM outbox WHERE key = ?", (key,)
            ).fetchone()
            # Also when the row was cancelled meanwhile: it did go out, so say so.
            db.execute(
                "UPDATE outbox SET status = 'SENT', sent_at = ?, attempts = attempts + 1,"
                " last_error = NULL WHERE key = ?",
                (now.isoformat(), key),
            )
            state, actions = machine.step(config, before, machine.Delivered(template, round_), now)
            self._save(db, household_id, state)
            if actions:
                self._apply(db, config, "DeliveryHold", state, actions, now)
            ledger.append(db, household_id, now, "Delivered", {"key": key, "template": template, "round": round_})
        return state

    def record_failure(self, key: str, error: Exception) -> None:
        with self.store.transaction() as db:
            # The type only. An error text can contain an address or a link with a token.
            db.execute(
                "UPDATE outbox SET attempts = attempts + 1, last_error = ? WHERE key = ?",
                (type(error).__name__, key),
            )

    def save_quiet_ticks(self, household_id: str, state: State) -> None:
        """Save the state after ticks that caused no action. Used by `core.replay`."""
        with self.store.transaction() as db:
            self._save(db, household_id, state)

    def _save(self, db: sqlite3.Connection, household_id: str, state: State) -> None:
        db.execute("UPDATE households SET state = ? WHERE id = ?", (_dump_state(state), household_id))

    def _apply(
        self,
        db: sqlite3.Connection,
        config: Config,
        kind: str,
        state: State,
        actions: list[machine.Action],
        now: datetime,
        extra: dict[str, Any] | None = None,
    ) -> None:
        household_id = config.household_id
        for action in actions:
            if isinstance(action, machine.Notify):
                # A newer message of the same kind replaces one that is still waiting,
                # so a channel that was down for days does not deliver a pile at once.
                db.execute(
                    "UPDATE outbox SET status = 'CANCELLED' WHERE household_id = ? AND channel = ?"
                    " AND recipient = ? AND template = ? AND status = 'PENDING'",
                    (household_id, action.channel, action.recipient, action.template),
                )
                _enqueue(db, household_id, action.key, action.channel, action.role,
                         action.recipient, action.template, action.round, now)
            elif isinstance(action, machine.IssueToken):
                _issue_token(db, household_id, "family", action.family_id, now)
            elif isinstance(action, machine.RevokeTokens):
                db.execute(
                    "UPDATE tokens SET revoked_at = ? WHERE household_id = ? AND role = 'family'"
                    " AND revoked_at IS NULL",
                    (now.isoformat(), household_id),
                )
            elif isinstance(action, machine.CancelPending):
                marks = ",".join("?" * len(action.templates))
                db.execute(
                    "UPDATE outbox SET status = 'CANCELLED' WHERE household_id = ? AND status = 'PENDING'"
                    f" AND template IN ({marks})",
                    (household_id, *action.templates),
                )
        ledger.append(
            db,
            household_id,
            now,
            kind,
            {
                "phase": state.phase.value,
                "round": state.round,
                "episode": state.episode,
                "missed": state.missed,
                "actions": [
                    {"type": type(a).__name__, **{k: _dump(v) for k, v in asdict(a).items()}} for a in actions
                ],
                **(extra or {}),
            },
        )

    def _load(self, db: sqlite3.Connection, household_id: str) -> tuple[Config, State]:
        row = db.execute("SELECT config, state FROM households WHERE id = ?", (household_id,)).fetchone()
        if row is None:
            raise UnknownHousehold(household_id)
        config_text, state_text = row
        cached = self._decoded  # only saves parsing; the text always comes from the database
        config = cached[2] if cached and cached[0] == config_text else _load_config(config_text)
        state = cached[3] if cached and cached[1] == state_text else _load_state(state_text)
        self._decoded = (config_text, state_text, config, state)
        return config, state


def _kind(events: tuple[Event, ...]) -> str:
    return "+".join(type(e).__name__ for e in events)


def _is_forward(before: State, after: State) -> bool:
    """Whether this change brings the opening of the binder closer."""
    entered = after.phase is not before.phase and after.phase in (
        Phase.ALERTING, Phase.AWAITING_CONFIRMATION, Phase.RELEASED
    )
    return entered or after.missed > before.missed


def _enqueue(
    db: sqlite3.Connection, household_id: str, key: str, channel: str, role: str,
    recipient: str, template: str, round_: int, now: datetime,
) -> None:
    # No "OR IGNORE": two different messages with one key would be a bug, and should fail loudly.
    db.execute(
        "INSERT INTO outbox (key, household_id, channel, role, recipient, template, round, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (key, household_id, channel, role, recipient, template, round_, now.isoformat()),
    )


def _issue_token(db: sqlite3.Connection, household_id: str, role: str, recipient: str, now: datetime) -> None:
    db.execute(
        "INSERT INTO tokens VALUES (?, ?, ?, ?, ?, NULL)",
        (secrets.token_urlsafe(32), household_id, role, recipient, now.isoformat()),
    )


# --- JSON ---


def _dump(value: Any) -> Any:
    if isinstance(value, timedelta):
        return value.total_seconds()
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _dump_config(config: Config) -> str:
    return json.dumps({f.name: _dump(getattr(config, f.name)) for f in fields(config)})


def _load_config(text: str) -> Config:
    raw = json.loads(text)
    defaults = {f.name: f.default for f in fields(Config)}
    for name, value in raw.items():
        if isinstance(value, list):
            raw[name] = tuple(value)
        elif isinstance(defaults[name], timedelta):
            raw[name] = timedelta(seconds=value)
    return Config(**raw)


def _dump_state(state: State) -> str:
    return json.dumps({f.name: _dump(getattr(state, f.name)) for f in fields(state)})


_STATE_TIMES = (
    "grid_start", "cycle_ends_at", "last_tick_at", "last_seen_at", "phase_since",
    "alerts_since", "alert_started_at", "next_alert_at", "next_reminder_at",
)


def _load_state(text: str) -> State:
    raw = json.loads(text)
    for name in _STATE_TIMES:
        if raw[name] is not None:
            raw[name] = datetime.fromisoformat(raw[name])
    raw["phase"] = Phase(raw["phase"])
    return State(**raw)
