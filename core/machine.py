"""The release protocol as a pure state machine.

    step(config, state, event, now) -> (new_state, actions)

There is no I/O, no clock and no model call in this file. Whether the binder is
released depends only on the events that came in and on the time passed as `now`.
Actions are plain data; `core.engine` stores them and `core.outbox` carries them out.

The binder is released only when all three hold (docs/PROTOCOL.md, M1):

1. the owner left at least `missed_cycles_to_alert` cycles unanswered in a row. Only a
   cycle whose check-in request was recorded as delivered can count,
2. `grace_period` has passed since the first alert of this episode was recorded as
   delivered, with no owner check-in,
3. the trusted contact confirmed this episode after that.

If time looks wrong (the clock went back, or ticks are missing, as after a restore), or if
the copy of the ledger's end outside the Sprite says that the disk was taken back, the
machine holds: it forgets every missed cycle, ends any alert or question under way, and
starts again with a new cycle. A restore can erase the owner's answer, so nothing counted
before it can be trusted. Nothing in here releases on a timer.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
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
    # The app has one delivery adapter, the in-app inbox. Alerts use every owner channel.
    owner_channels: tuple[str, ...] = ("inbox",)
    contact_channels: tuple[str, ...] = ("inbox",)
    family_channels: tuple[str, ...] = ("inbox",)
    family_ids: tuple[str, ...] = ("family-1",)

    cycle: timedelta = timedelta(days=7)
    missed_cycles_to_alert: int = 3
    grace_period: timedelta = timedelta(hours=72)
    alert_interval: timedelta = timedelta(hours=12)
    confirm_reminder_interval: timedelta = timedelta(hours=48)
    deny_pause: timedelta = timedelta(days=7)
    # Check-ins stay on a weekly grid, so a wake-up that comes a few minutes late
    # does not push every later one back. If a notice is delivered later than this, the
    # cycle is stretched to the following slot so the owner still gets a full cycle.
    late_notice_tolerance: timedelta = timedelta(hours=12)
    # How often the schedule sends a Tick. A gap of more than twice this is a hold.
    tick_interval: timedelta = timedelta(hours=1)

    def __post_init__(self) -> None:
        if not (self.owner_channels and self.contact_channels and self.family_channels):
            raise ValueError("every role needs at least one channel")
        if not self.family_ids:
            raise ValueError("at least one family member is required")
        if self.missed_cycles_to_alert < 1:
            raise ValueError("missed_cycles_to_alert must be at least 1")
        if not timedelta(0) <= self.late_notice_tolerance < self.cycle:
            raise ValueError("late_notice_tolerance must be shorter than a cycle")
        for name in ("cycle", "grace_period", "alert_interval", "confirm_reminder_interval",
                     "deny_pause", "tick_interval"):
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
    """The trusted contact says the owner cannot answer. Good for one episode only."""

    episode: str


@dataclass(frozen=True)
class ContactDeny:
    """The trusted contact says the owner is fine. Good for one episode only."""

    episode: str


@dataclass(frozen=True)
class Delivered:
    """The outbox recorded a delivery."""

    template: str
    round: int


@dataclass(frozen=True)
class LedgerMismatch:
    """The copy of the ledger's end outside the Sprite says that this disk was taken back."""


Event = Tick | OwnerCheckIn | ContactConfirm | ContactDeny | Delivered | LedgerMismatch


# --- Actions --------------------------------------------------------------


@dataclass(frozen=True)
class Notify:
    channel: str
    role: str  # "owner", "contact" or "family"
    recipient: str
    template: str
    round: int
    # Idempotency key: household, round, stage, recipient, channel, time of issue. The time
    # keeps keys apart when a restored checkpoint makes the same round happen twice.
    key: str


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
class Ignored:
    """The event was valid but changed nothing. Kept in the ledger."""

    reason: str


@dataclass(frozen=True)
class Held:
    """Time looked wrong. The ledger keeps this as the record of the gap."""

    reason: str
    last_tick_at: datetime
    phase_before: str


Action = Notify | IssueToken | RevokeTokens | CancelPending | Ignored | Held


# --- State ----------------------------------------------------------------


@dataclass(frozen=True)
class State:
    phase: Phase
    # Goes up each time a cycle opens or a phase starts, so that messages from
    # different rounds never share an idempotency key.
    round: int
    grid_start: datetime
    cycle_ends_at: datetime
    last_tick_at: datetime
    last_seen_at: datetime  # the time of the latest event of any kind
    notice_delivered: bool = False
    answered_this_cycle: bool = False
    missed: int = 0
    # The run of alerts under way, or the last one. A contact's answer names the episode it
    # is about. Combine time and round: a restore can repeat a round and a
    # clock rollback can repeat a timestamp. HOLD also rotates the contact link.
    episode: str = ""
    phase_since: datetime | None = None
    alerts_since: datetime | None = None  # first alert issued; sets the 12-hour rhythm
    alert_started_at: datetime | None = None  # first alert recorded as delivered; starts the 72 hours
    next_alert_at: datetime | None = None
    next_reminder_at: datetime | None = None


def start(config: Config, now: datetime) -> tuple[State, list[Action]]:
    """Enrol a household. The first check-in notice is issued immediately."""
    now = _utc(now)
    state = State(
        phase=Phase.ACTIVE,
        round=1,
        grid_start=now,
        cycle_ends_at=now + config.cycle,
        last_tick_at=now,
        last_seen_at=now,
        phase_since=now,
    )
    return state, _check_in_notice(config, state, now)


def step(config: Config, state: State, event: Event, now: datetime) -> tuple[State, list[Action]]:
    now = _utc(now)
    problem = _time_problem(config, state, now)
    if isinstance(event, LedgerMismatch):
        # Unlike a gap, this closes an open binder too, whatever the copy outside says about it.
        # What the disk lost may include the owner closing it.
        state, actions = _hold(config, state, "anchor mismatch", now)
    elif problem and state.phase is not Phase.RELEASED:
        state, actions = _hold(config, state, problem, now)
        if isinstance(event, OwnerCheckIn):
            state, _ = _on_owner_check_in(config, state, now)
        elif isinstance(event, (ContactConfirm, ContactDeny)):
            actions.append(Ignored("answer refused because time looked wrong"))
        # A delivery completing across the gap belongs to the cancelled round.
    elif isinstance(event, OwnerCheckIn):
        state, actions = _on_owner_check_in(config, state, now)
    elif isinstance(event, Delivered):
        state, actions = _on_delivered(config, state, event, now)
    elif isinstance(event, Tick):
        state, actions = _on_tick(config, state, now)
    elif isinstance(event, ContactConfirm):
        state, actions = _on_contact_confirm(config, state, event, now)
    elif isinstance(event, ContactDeny):
        state, actions = _on_contact_deny(config, state, event, now)
    else:
        raise TypeError(f"unknown event: {event!r}")
    if isinstance(event, Tick) or any(isinstance(a, Held) for a in actions):
        state = replace(state, last_tick_at=now)
    return replace(state, last_seen_at=now), actions


def step_all(
    config: Config, state: State, events: Iterable[Event], now: datetime
) -> tuple[State, list[Action]]:
    """Several events with the same time. The owner's answer goes first, so it wins."""
    actions: list[Action] = []
    for event in sorted(events, key=lambda e: not isinstance(e, OwnerCheckIn)):
        state, more = step(config, state, event, now)
        actions += more
    return state, actions


# --- Transitions ----------------------------------------------------------


def _time_problem(config: Config, state: State, now: datetime) -> str | None:
    if now < max(state.last_seen_at, state.last_tick_at):
        return "the clock went back"
    if now - state.last_tick_at > 2 * config.tick_interval:
        return "ticks are missing"
    return None


def _hold(config: Config, state: State, reason: str, now: datetime) -> tuple[State, list[Action]]:
    """Back to the start: no missed cycles, no episode, so no valid form or family link."""
    held = Held(reason, state.last_tick_at, state.phase.value)
    state, notice = _open_cycle(config, replace(state, episode="", grid_start=now, phase_since=now), 0, now)
    cancel = CancelPending(("owner_check_in", "owner_alert", "contact_confirm_request", "family_release"))
    return state, [held, RevokeTokens(), cancel, *notice]


def _on_tick(config: Config, state: State, now: datetime) -> tuple[State, list[Action]]:
    if state.phase is Phase.ACTIVE:
        if now < state.cycle_ends_at:
            return state, []
        # An undelivered cycle breaks the run just as an answer does.
        missed = state.missed + 1 if state.notice_delivered and not state.answered_this_cycle else 0
        if missed >= config.missed_cycles_to_alert:
            return _start_alerting(config, replace(state, missed=missed), now)
        return _open_cycle(config, state, missed, now)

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

    if state.phase is Phase.PAUSED and now >= state.phase_since + config.deny_pause:
        return _start_alerting(config, state, now)
    return state, []  # RELEASED: only the owner can change this


def _on_delivered(
    config: Config, state: State, event: Delivered, now: datetime
) -> tuple[State, list[Action]]:
    if event.round != state.round:
        return state, []  # about a round that is already over
    if event.template == "owner_check_in" and state.phase is Phase.ACTIVE and not state.notice_delivered:
        return replace(state, notice_delivered=True, cycle_ends_at=_cycle_end(config, state, now)), []
    if event.template == "owner_alert" and state.phase is Phase.ALERTING and state.alert_started_at is None:
        return replace(state, alert_started_at=now), []
    return state, []


def _on_owner_check_in(config: Config, state: State, now: datetime) -> tuple[State, list[Action]]:
    if state.phase is Phase.ACTIVE:
        return replace(state, answered_this_cycle=True, missed=0), []

    back = _active(config, state, 0, now)
    back = replace(
        back, cycle_ends_at=_grid_after(state.grid_start, config.cycle, now), answered_this_cycle=True
    )
    actions: list[Action] = [
        CancelPending(("owner_alert", "contact_confirm_request", "family_release"))
    ]
    if state.phase is Phase.RELEASED:
        actions.append(RevokeTokens())
        for family_id in config.family_ids:
            actions += _notify(
                config, back, now, "family", family_id, config.family_channels, "false_alarm", "false-alarm"
            )
        actions += _notify(
            config, back, now, "contact", "contact", config.contact_channels, "false_alarm", "false-alarm"
        )
    return back, actions


def _on_contact_confirm(
    config: Config, state: State, event: ContactConfirm, now: datetime
) -> tuple[State, list[Action]]:
    refusal = _why_not(config, state, event.episode, now)
    if refusal:
        return state, [Ignored(refusal)]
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
            config, released, now, "family", family_id, config.family_channels, "family_release", "release"
        )
    return released, actions


def _on_contact_deny(
    config: Config, state: State, event: ContactDeny, now: datetime
) -> tuple[State, list[Action]]:
    refusal = _why_not(config, state, event.episode, now)
    if refusal:
        return state, [Ignored(refusal)]
    paused = replace(
        state,
        phase=Phase.PAUSED,
        round=state.round + 1,
        phase_since=now,
        alerts_since=None,
        alert_started_at=None,
        next_alert_at=None,
        next_reminder_at=None,
    )
    return paused, [CancelPending(("owner_alert", "contact_confirm_request"))]


# --- Helpers --------------------------------------------------------------


def _why_not(config: Config, state: State, episode: str, now: datetime) -> str | None:
    """Why the contact's answer does not count, or None if it does."""
    if state.phase is Phase.RELEASED:
        return "already released; only the owner can take it back"
    if state.phase not in (Phase.ALERTING, Phase.AWAITING_CONFIRMATION):
        return "nobody is being asked right now"
    if episode != state.episode:
        return "this answer belongs to another episode"
    if state.phase is Phase.ALERTING and not _grace_is_over(config, state, now):
        return "the grace period has not ended"
    # Still ALERTING is fine here: the tick that notices the end of the 72 hours may be late.
    return None


def _grace_is_over(config: Config, state: State, now: datetime) -> bool:
    return state.alert_started_at is not None and now - state.alert_started_at >= config.grace_period


def _active(config: Config, state: State, missed: int, now: datetime) -> State:
    """A new cycle, with everything about earlier alerts cleared."""
    return State(
        phase=Phase.ACTIVE,
        round=state.round + 1,
        grid_start=state.grid_start,
        cycle_ends_at=_cycle_end(config, state, now),
        last_tick_at=state.last_tick_at,
        last_seen_at=state.last_seen_at,
        missed=missed,
        episode=state.episode,
        phase_since=state.phase_since if state.phase is Phase.ACTIVE else now,
    )


def _open_cycle(config: Config, state: State, missed: int, now: datetime) -> tuple[State, list[Action]]:
    opened = _active(config, state, missed, now)
    return opened, _check_in_notice(config, opened, now)


def _cycle_end(config: Config, state: State, asked_at: datetime) -> datetime:
    return _grid_after(state.grid_start, config.cycle, asked_at + config.cycle - config.late_notice_tolerance)


def _start_alerting(config: Config, state: State, now: datetime) -> tuple[State, list[Action]]:
    alerting = replace(
        state,
        phase=Phase.ALERTING,
        round=state.round + 1,
        episode=f"{state.round + 1}-{_stamp(now)}",
        phase_since=now,
        alerts_since=now,
        alert_started_at=None,
        next_alert_at=now,
        next_reminder_at=None,
    )
    alerting, alerts = _alerts_if_due(config, alerting, now)
    return alerting, [CancelPending(("owner_check_in",)), *alerts]


def _alerts_if_due(config: Config, state: State, now: datetime) -> tuple[State, list[Action]]:
    if now < state.next_alert_at:
        return state, []
    number = (now - state.alerts_since) // config.alert_interval
    actions = _notify(
        config, state, now, "owner", "owner", config.owner_channels, "owner_alert", f"alert-{number}"
    )
    upcoming = _grid_after(state.alerts_since, config.alert_interval, now)
    return replace(state, next_alert_at=upcoming), actions


def _ask_contact(config: Config, state: State, now: datetime) -> list[Action]:
    number = (now - state.phase_since) // config.confirm_reminder_interval
    return _notify(
        config,
        state,
        now,
        "contact",
        "contact",
        config.contact_channels,
        "contact_confirm_request",
        f"confirm-{number}",
    )


def _check_in_notice(config: Config, state: State, now: datetime) -> list[Action]:
    # A routine check-in uses the owner's first channel. Alerts use all of them.
    return _notify(
        config, state, now, "owner", "owner", config.owner_channels[:1], "owner_check_in", "check-in"
    )


def _notify(
    config: Config,
    state: State,
    now: datetime,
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
            round=state.round,
            key=f"{config.household_id}:{state.round}:{stage}:{recipient}:{channel}:{_stamp(now)}",
        )
        for channel in channels
    ]


def _stamp(now: datetime) -> str:
    return f"{now:%Y%m%dT%H%M%S%f}"


def _grid_after(origin: datetime, period: timedelta, moment: datetime) -> datetime:
    """The first `origin + n * period` that is strictly after `moment`."""
    return origin + ((moment - origin) // period + 1) * period


def _utc(now: datetime) -> datetime:
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    return now if now.tzinfo is timezone.utc else now.astimezone(timezone.utc)
