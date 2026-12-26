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

    def active_token(self, household_id: str, recipient: str, role: str | None = None) -> str | None:
        with self.store.reading() as db:
            row = db.execute(
                "SELECT token FROM tokens WHERE household_id = ? AND recipient = ? AND role = ?"
                " AND revoked_at IS NULL ORDER BY rowid DESC LIMIT 1",
                (household_id, recipient, role or recipient),
            ).fetchone()
        return row[0] if row else None

    def awaiting_owner(self, household_id: str) -> bool:
        if not self.store.converted:
            return False
        with self.store.reading() as db:
            return db.execute(
                "SELECT kind FROM ledger WHERE household_id=? ORDER BY seq DESC LIMIT 1", (household_id,)
            ).fetchone() == ("OfflineImport",)

    # --- Writing ---

    def enrol(self, config: Config, profile: Profile) -> State:
        now = self.clock.now()
        if self.store.converted:
            raise ValueError("전환한 가계 파일에는 새 가구를 추가할 수 없습니다.")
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
            if self.awaiting_owner(household_id):
                # 구형 알림·확인·시간 증거를 승계하지 않는다. 새 소유자가 직접 응답해야 시작한다.
                if any(isinstance(event, machine.Tick) for event in events):
                    raise ValueError("소유자 재확인 전에는 주기를 진행할 수 없습니다.")
                if len(events) != 1 or not isinstance(events[0], machine.OwnerCheckIn):
                    return before, []
                if now < before.last_seen_at:
                    raise ValueError("전환 시각보다 이른 재확인은 허용되지 않습니다.")
                state, _ = machine.start(config, now)
                state = replace(state, round=before.round + 1, answered_this_cycle=True)
                for role, recipient in [("contact", "contact"), *(("member", f) for f in config.family_ids)]:
                    _issue_token(db, household_id, role, recipient, now)
                self._save(db, household_id, state)
                self._apply(db, config, "OwnerReconfirmed", state, [], now)
                return state, []
            if request_id is not None:
                fresh = db.execute(
                    "INSERT OR IGNORE INTO requests VALUES (?, ?)", (household_id, request_id)
                ).rowcount
                if not fresh:
                    return before, []
            state, actions = machine.step_all(config, before, events, now)
            self._save(db, household_id, state)
            if actions or any(not isinstance(e, machine.Tick) for e in events):
                # A tick that did nothing only moves `last_tick_at`. It gets no ledger row.
                self._apply(db, config, "+".join(type(e).__name__ for e in events), state, actions, now)
        return state, actions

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
            if self.awaiting_owner(household_id):
                raise ValueError("소유자 재확인 전에는 모의 시계를 진행할 수 없습니다.")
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
            elif isinstance(action, machine.Held):
                # A previously rendered form and its URL must both stop working.
                db.execute(
                    "UPDATE tokens SET revoked_at = ? WHERE household_id = ? AND role = 'contact'"
                    " AND revoked_at IS NULL",
                    (now.isoformat(), household_id),
                )
                _issue_token(db, household_id, "contact", "contact", now)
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
    recipient: str, template: str, round_: int, now: datetime,
) -> None:
    # No "OR IGNORE": two different messages with one key would be a bug, and should fail loudly.
    db.execute(
        "INSERT INTO outbox (key, household_id, channel, role, recipient, template, round, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (key, household_id, channel, role, recipient, template, round_, now.isoformat()),
    )


def _issue_token(db: sqlite3.Connection, household_id: str, role: str, recipient: str, now: datetime) -> None:
    prefix = "v2." if db.execute("PRAGMA user_version").fetchone() == (2,) else ""
    db.execute(
        "INSERT INTO tokens VALUES (?, ?, ?, ?, ?, NULL)",
        (prefix + secrets.token_urlsafe(32), household_id, role, recipient, now.isoformat()),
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
