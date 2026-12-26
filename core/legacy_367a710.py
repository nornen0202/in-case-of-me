"""The release protocol as a pure state machine.

    step(config, state, event, now) -> (new_state, actions)

There is no I/O, no clock and no model call in this file. Whether the binder is
released depends only on the events that came in and on the time passed as `now`.
Actions are plain data; `core.engine` stores them and `core.outbox` carries them out.

The binder is released only when all three hold (docs/PROTOCOL.md, M1):

1. the owner missed at least `missed_cycles_to_alert` consecutive check-in cycles,
2. `grace_period` of alerts has passed since then with no owner check-in,
3. the trusted contact confirmed after the grace period ended.

Nothing in here releases on a timer. If the contact never answers, nothing opens.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import Enum


class Phase(str, Enum):
    ACTIVE = "ACTIVE"
    ALERTING = "ALERTING"
    AWAITING_CONFIRMATION = "AWAITING_CONFIRMATION"
    PAUSED = "PAUSED"
    RELEASED = "RELEASED"


@dataclass(frozen=True)
class Config:
    household_id: str
    owner_channels: tuple[str, ...] = ("push", "email")
    contact_channels: tuple[str, ...] = ("email",)
    family_channels: tuple[str, ...] = ("email",)
    family_ids: tuple[str, ...] = ("family-1",)

    cycle: timedelta = timedelta(days=7)
    missed_cycles_to_alert: int = 3
    grace_period: timedelta = timedelta(hours=72)
    alert_interval: timedelta = timedelta(hours=12)
    confirm_reminder_interval: timedelta = timedelta(hours=48)
    deny_pause: timedelta = timedelta(days=7)
    # Check-ins stay on a weekly grid, so a wake-up that comes a few minutes late
    # does not push every later one back. If a notice goes out later than this, the
    # cycle is stretched to the following slot so the owner still gets a full cycle.
    late_notice_tolerance: timedelta = timedelta(hours=12)

    def __post_init__(self) -> None:
        if not (self.owner_channels and self.contact_channels and self.family_channels):
            raise ValueError("every role needs at least one channel")
        if not self.family_ids:
            raise ValueError("at least one family member is required")
        if self.missed_cycles_to_alert < 1:
            raise ValueError("missed_cycles_to_alert must be at least 1")
        if not timedelta(0) <= self.late_notice_tolerance < self.cycle:
            raise ValueError("late_notice_tolerance must be shorter than a cycle")
        for name in ("cycle", "grace_period", "alert_interval", "confirm_reminder_interval", "deny_pause"):
            if getattr(self, name) <= timedelta(0):
                raise ValueError(f"{name} must be positive")


# --- Events ---------------------------------------------------------------


@dataclass(frozen=True)
class Tick:
    """Time has passed. Sent by the scheduled wake-up."""


@dataclass(frozen=True)
class OwnerCheckIn:
    """The owner pressed the button. Opening the link is not enough."""


@dataclass(frozen=True)
class ContactConfirm:
    """The trusted contact says the owner cannot answer."""


@dataclass(frozen=True)
class ContactDeny:
    """The trusted contact says the owner is fine."""


Event = Tick | OwnerCheckIn | ContactConfirm | ContactDeny


# --- Actions --------------------------------------------------------------


@dataclass(frozen=True)
class Notify:
    channel: str
    role: str  # "owner", "contact" or "family"
    recipient: str
    template: str
    key: str  # idempotency key: household, round, stage, recipient, channel


@dataclass(frozen=True)
class IssueToken:
    family_id: str
    round: int


@dataclass(frozen=True)
class RevokeTokens:
    """Revoke every family token of this household."""


@dataclass(frozen=True)
class CancelPending:
    """Do not send messages with these templates if they are still waiting."""

    templates: tuple[str, ...]


@dataclass(frozen=True)
class RequestCheckpoint:
    key: str
    reason: str


@dataclass(frozen=True)
class Ignored:
    """The event was valid but changed nothing. Kept in the ledger."""

    reason: str


Action = Notify | IssueToken | RevokeTokens | CancelPending | RequestCheckpoint | Ignored


# --- State ----------------------------------------------------------------


@dataclass(frozen=True)
class State:
    phase: Phase
    # Goes up each time a cycle opens or a phase starts, so that messages from
    # different rounds never share an idempotency key.
    round: int
    grid_start: datetime
    cycle_ends_at: datetime
    answered_this_cycle: bool = False
    missed: int = 0
    phase_since: datetime | None = None
    alerts_since: datetime | None = None
    next_alert_at: datetime | None = None
    next_reminder_at: datetime | None = None


def start(config: Config, now: datetime) -> tuple[State, list[Action]]:
    """Enrol a household. The first check-in notice goes out immediately."""
    _require_aware(now)
    state = State(
        phase=Phase.ACTIVE,
        round=1,
        grid_start=now,
        cycle_ends_at=now + config.cycle,
        phase_since=now,
    )
    return state, _check_in_notice(config, state)


def step(config: Config, state: State, event: Event, now: datetime) -> tuple[State, list[Action]]:
    _require_aware(now)
    if isinstance(event, Tick):
        return _on_tick(config, state, now)
    if isinstance(event, OwnerCheckIn):
        return _on_owner_check_in(config, state, now)
    if isinstance(event, ContactConfirm):
        return _on_contact_confirm(config, state, now)
    if isinstance(event, ContactDeny):
        return _on_contact_deny(config, state, now)
    raise TypeError(f"unknown event: {event!r}")


def next_due(config: Config, state: State) -> datetime | None:
    """When the next tick will change something, or None if only a person can."""
    if state.phase is Phase.ACTIVE:
        return state.cycle_ends_at
    if state.phase is Phase.ALERTING:
        return min(state.next_alert_at, state.alerts_since + config.grace_period)
    if state.phase is Phase.AWAITING_CONFIRMATION:
        return min(state.next_alert_at, state.next_reminder_at)
    if state.phase is Phase.PAUSED:
        return state.phase_since + config.deny_pause
    return None


# --- Transitions ----------------------------------------------------------


def _on_tick(config: Config, state: State, now: datetime) -> tuple[State, list[Action]]:
    if state.phase is Phase.ACTIVE:
        if now < state.cycle_ends_at:
            return state, []
        # However late this tick is, it closes exactly one cycle. If the Sprite was
        # down for a month, the owner was not asked, so the month is not silence.
        missed = 0 if state.answered_this_cycle else state.missed + 1
        if missed >= config.missed_cycles_to_alert:
            return _start_alerting(config, replace(state, missed=missed), now)
        opened = replace(
            state,
            round=state.round + 1,
            cycle_ends_at=_grid_after(
                state.grid_start, config.cycle, now + config.cycle - config.late_notice_tolerance
            ),
            answered_this_cycle=False,
            missed=missed,
        )
        return opened, _check_in_notice(config, opened)

    if state.phase is Phase.ALERTING:
        if _grace_is_over(config, state, now):
            asked = replace(
                state,
                phase=Phase.AWAITING_CONFIRMATION,
                round=state.round + 1,
                phase_since=now,
                next_reminder_at=now + config.confirm_reminder_interval,
            )
            asked, alerts = _alerts_if_due(config, asked, now)
            return asked, [*alerts, *_ask_contact(config, asked, now)]
        return _alerts_if_due(config, state, now)

    if state.phase is Phase.AWAITING_CONFIRMATION:
        state, actions = _alerts_if_due(config, state, now)
        if now >= state.next_reminder_at:
            actions += _ask_contact(config, state, now)
            state = replace(
                state,
                next_reminder_at=_grid_after(state.phase_since, config.confirm_reminder_interval, now),
            )
        return state, actions

    if state.phase is Phase.PAUSED:
        if now >= state.phase_since + config.deny_pause:
            return _start_alerting(config, state, now)
        return state, []

    return state, []  # RELEASED: only the owner can change this


def _on_owner_check_in(config: Config, state: State, now: datetime) -> tuple[State, list[Action]]:
    if state.phase is Phase.ACTIVE:
        return replace(state, answered_this_cycle=True, missed=0), []

    back = State(
        phase=Phase.ACTIVE,
        round=state.round + 1,
        grid_start=state.grid_start,
        cycle_ends_at=_grid_after(state.grid_start, config.cycle, now),
        answered_this_cycle=True,
        phase_since=now,
    )
    actions: list[Action] = [
        CancelPending(("owner_alert", "contact_confirm_request", "family_release"))
    ]
    if state.phase is Phase.RELEASED:
        actions.append(RevokeTokens())
        for family_id in config.family_ids:
            actions += _notify(
                config, back, "family", family_id, config.family_channels, "false_alarm", "false-alarm"
            )
        actions += _notify(
            config, back, "contact", "contact", config.contact_channels, "false_alarm", "false-alarm"
        )
    return back, actions


def _on_contact_confirm(config: Config, state: State, now: datetime) -> tuple[State, list[Action]]:
    if state.phase is Phase.RELEASED:
        return state, [Ignored("already released")]
    if not _contact_may_decide(config, state, now):
        return state, [Ignored("confirmation before the grace period ended")]

    released = replace(
        state,
        phase=Phase.RELEASED,
        round=state.round + 1,
        phase_since=now,
        next_alert_at=None,
        next_reminder_at=None,
    )
    actions: list[Action] = [CancelPending(("contact_confirm_request",))]
    for family_id in config.family_ids:
        actions.append(IssueToken(family_id, released.round))
        actions += _notify(
            config, released, "family", family_id, config.family_channels, "family_release", "release"
        )
    actions.append(_checkpoint(config, released, "released"))
    return released, actions


def _on_contact_deny(config: Config, state: State, now: datetime) -> tuple[State, list[Action]]:
    if state.phase is Phase.RELEASED:
        return state, [Ignored("already released; only the owner can take it back")]
    if not _contact_may_decide(config, state, now):
        return state, [Ignored("denial while no confirmation was being asked for")]
    paused = replace(
        state,
        phase=Phase.PAUSED,
        round=state.round + 1,
        phase_since=now,
        alerts_since=None,
        next_alert_at=None,
        next_reminder_at=None,
    )
    return paused, [CancelPending(("owner_alert", "contact_confirm_request"))]


# --- Helpers --------------------------------------------------------------


def _grace_is_over(config: Config, state: State, now: datetime) -> bool:
    return now >= state.alerts_since + config.grace_period


def _contact_may_decide(config: Config, state: State, now: datetime) -> bool:
    """True once the grace period has ended, even if the tick that notices it is late."""
    if state.phase is Phase.AWAITING_CONFIRMATION:
        return True
    return state.phase is Phase.ALERTING and _grace_is_over(config, state, now)


def _start_alerting(config: Config, state: State, now: datetime) -> tuple[State, list[Action]]:
    # The grace period starts when the first alert goes out, not when it was due.
    alerting = replace(
        state,
        phase=Phase.ALERTING,
        round=state.round + 1,
        phase_since=now,
        alerts_since=now,
        next_alert_at=now,
        next_reminder_at=None,
    )
    checkpoint = _checkpoint(config, alerting, "alerting")
    alerting, alerts = _alerts_if_due(config, alerting, now)
    return alerting, [CancelPending(("owner_check_in",)), *alerts, checkpoint]


def _alerts_if_due(config: Config, state: State, now: datetime) -> tuple[State, list[Action]]:
    if now < state.next_alert_at:
        return state, []
    number = (now - state.alerts_since) // config.alert_interval
    actions = _notify(
        config, state, "owner", "owner", config.owner_channels, "owner_alert", f"alert-{number}"
    )
    upcoming = _grid_after(state.alerts_since, config.alert_interval, now)
    return replace(state, next_alert_at=upcoming), actions


def _ask_contact(config: Config, state: State, now: datetime) -> list[Action]:
    number = (now - state.phase_since) // config.confirm_reminder_interval
    return _notify(
        config,
        state,
        "contact",
        "contact",
        config.contact_channels,
        "contact_confirm_request",
        f"confirm-{number}",
    )


def _check_in_notice(config: Config, state: State) -> list[Action]:
    # A routine check-in uses the owner's first channel. Alerts use all of them.
    return _notify(
        config, state, "owner", "owner", config.owner_channels[:1], "owner_check_in", "check-in"
    )


def _notify(
    config: Config,
    state: State,
    role: str,
    recipient: str,
    channels: tuple[str, ...],
    template: str,
    stage: str,
) -> list[Action]:
    return [
        Notify(
            channel=channel,
            role=role,
            recipient=recipient,
            template=template,
            key=f"{config.household_id}:{state.round}:{stage}:{recipient}:{channel}",
        )
        for channel in channels
    ]


def _checkpoint(config: Config, state: State, reason: str) -> RequestCheckpoint:
    return RequestCheckpoint(key=f"{config.household_id}:{state.round}:checkpoint", reason=reason)


def _grid_after(origin: datetime, period: timedelta, moment: datetime) -> datetime:
    """The first `origin + n * period` that is strictly after `moment`."""
    return origin + ((moment - origin) // period + 1) * period


def _require_aware(now: datetime) -> None:
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
