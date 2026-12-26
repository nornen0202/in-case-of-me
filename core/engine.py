"""Connects the pure state machine to storage.

One event is one transaction: the ledger row, the new state, token changes and the
messages to send are saved together. Nothing is delivered here. After the commit,
`core.outbox.Dispatcher` delivers what is waiting, and can be run again after a crash.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timedelta
from typing import Any

from core import ledger, machine
from core.clock import Clock
from core.machine import Config, Event, Phase, State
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


class UnknownHousehold(LookupError):
    pass


class Engine:
    def __init__(self, store: Store, clock: Clock) -> None:
        self.store = store
        self.clock = clock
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

    def active_token(self, household_id: str, recipient: str) -> str | None:
        with self.store.reading() as db:
            row = db.execute(
                "SELECT token FROM tokens WHERE household_id = ? AND recipient = ?"
                " AND revoked_at IS NULL ORDER BY rowid DESC LIMIT 1",
                (household_id, recipient),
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
            self._apply(db, config, "Enrolled", state, actions, now)
        return state

    def handle(self, household_id: str, event: Event) -> tuple[State, list[machine.Action]]:
        now = self.clock.now()
        if isinstance(event, machine.Tick):
            # Most ticks change nothing. Look first, and take the write lock only if needed.
            config, state = self.load(household_id)
            if machine.step(config, state, event, now) == (state, []):
                return state, []
        with self.store.transaction() as db:
            config, before = self._load(db, household_id)
            state, actions = machine.step(config, before, event, now)
            if isinstance(event, machine.Tick) and state == before and not actions:
                return state, []
            db.execute("UPDATE households SET state = ? WHERE id = ?", (_dump_state(state), household_id))
            self._apply(db, config, type(event).__name__, state, actions, now)
        return state, actions

    def _apply(
        self,
        db: sqlite3.Connection,
        config: Config,
        kind: str,
        state: State,
        actions: list[machine.Action],
        now: datetime,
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
                         action.recipient, action.template, now)
            elif isinstance(action, machine.RequestCheckpoint):
                _enqueue(db, household_id, action.key, "checkpoint", "system", "sprite", action.reason, now)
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
                "missed": state.missed,
                "actions": [{"type": type(a).__name__, **asdict(a)} for a in actions],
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


def _enqueue(
    db: sqlite3.Connection, household_id: str, key: str, channel: str, role: str,
    recipient: str, template: str, now: datetime,
) -> None:
    # No "OR IGNORE": two different messages with one key would be a bug, and should fail loudly.
    db.execute(
        "INSERT INTO outbox (key, household_id, channel, role, recipient, template, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (key, household_id, channel, role, recipient, template, now.isoformat()),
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


_STATE_TIMES = ("grid_start", "cycle_ends_at", "phase_since", "alerts_since", "next_alert_at", "next_reminder_at")


def _load_state(text: str) -> State:
    raw = json.loads(text)
    for name in _STATE_TIMES:
        if raw[name] is not None:
            raw[name] = datetime.fromisoformat(raw[name])
    raw["phase"] = Phase(raw["phase"])
    return State(**raw)
