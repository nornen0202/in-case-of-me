"""The state machine, transition by transition."""

from datetime import datetime, timedelta, timezone

import pytest

from core.machine import (
    CancelPending,
    Config,
    ContactConfirm,
    ContactDeny,
    Delivered,
    Held,
    Ignored,
    IssueToken,
    Notify,
    OwnerCheckIn,
    Phase,
    RevokeTokens,
    Tick,
    start,
    step,
    step_all,
)

T0 = datetime(2027, 1, 4, 9, tzinfo=timezone.utc)
DAY, HOUR = timedelta(days=1), timedelta(hours=1)
CONFIG = Config(household_id="h", owner_channels=("inbox", "second"), family_ids=("maya", "sam"))


class Run:
    """Feeds events to the machine. Ticks come every hour and messages are delivered at once."""

    def __init__(self, config: Config = CONFIG, delivers: bool = True) -> None:
        self.config, self.delivers, self.now = config, delivers, T0
        self.state, self.actions = start(config, T0)
        self._deliver()

    def _deliver(self) -> None:
        if self.delivers:
            for a in self.actions:
                if isinstance(a, Notify):
                    self.state, _ = step(self.config, self.state, Delivered(a.template, a.round), self.now)

    def once(self, offset: timedelta, *events):
        """Only these events, with no ticks before them."""
        self.now = T0 + offset
        self.state, self.actions = step_all(self.config, self.state, events or (Tick(),), self.now)
        self._deliver()
        return self

    def at(self, offset: timedelta, *events):
        """Hourly ticks up to `offset`, then the events."""
        while (due := self.state.last_tick_at - T0 + HOUR) < offset or (due == offset and events):
            self.once(due)
        return self.once(offset, *events)

    def confirm(self):
        return ContactConfirm(self.state.episode)

    def deny(self):
        return ContactDeny(self.state.episode)

    def sent(self, template: str) -> list[Notify]:
        return [a for a in self.actions if isinstance(a, Notify) and a.template == template]

    def has(self, kind: type) -> bool:
        return any(isinstance(a, kind) for a in self.actions)

    def alerting(self):
        self.at(21 * DAY)
        assert self.state.phase is Phase.ALERTING
        return self

    def awaiting(self):
        self.alerting().at(24 * DAY)
        assert self.state.phase is Phase.AWAITING_CONFIRMATION
        return self

    def released(self):
        self.awaiting().at(25 * DAY)
        self.once(25 * DAY, self.confirm())
        assert self.state.phase is Phase.RELEASED
        return self


def test_defaults_match_the_agreed_design():
    assert CONFIG.cycle == timedelta(days=7)
    assert CONFIG.missed_cycles_to_alert == 3
    assert CONFIG.grace_period == timedelta(hours=72)
    assert CONFIG.alert_interval == timedelta(hours=12)
    assert CONFIG.confirm_reminder_interval == timedelta(hours=48)
    assert CONFIG.deny_pause == timedelta(days=7)


def test_enrolment_sends_a_check_in_on_the_first_channel_only():
    run = Run()
    assert [n.channel for n in run.sent("owner_check_in")] == ["inbox"]


def test_nothing_happens_inside_a_cycle():
    run = Run().at(7 * DAY - timedelta(seconds=1))
    assert run.actions == [] and run.state.missed == 0


def test_an_answered_cycle_is_not_a_miss():
    run = Run().at(2 * DAY, OwnerCheckIn()).at(7 * DAY)
    assert run.state.missed == 0
    assert run.sent("owner_check_in")


def test_a_check_in_resets_the_count():
    run = Run().at(7 * DAY).at(14 * DAY)
    assert run.state.missed == 2
    run.at(15 * DAY, OwnerCheckIn())
    assert run.state.missed == 0
    run.at(21 * DAY)
    assert run.state.phase is Phase.ACTIVE and run.state.missed == 0


def test_three_missed_cycles_start_the_alerts_on_every_channel():
    run = Run().at(7 * DAY).at(14 * DAY)
    assert run.state.phase is Phase.ACTIVE
    run.at(21 * DAY)
    assert run.state.phase is Phase.ALERTING
    assert {n.channel for n in run.sent("owner_alert")} == {"inbox", "second"}


def test_alerts_repeat_every_12_hours():
    run = Run().alerting()
    times = []
    for h in range(1, 72):
        if run.at(21 * DAY + h * HOUR).sent("owner_alert"):
            times.append(h)
    assert times == [12, 24, 36, 48, 60]


def test_check_in_during_alerts_goes_back_to_active_on_the_same_weekly_grid():
    run = Run().alerting().at(22 * DAY, OwnerCheckIn())
    assert run.state.phase is Phase.ACTIVE and run.state.missed == 0
    assert run.state.cycle_ends_at == T0 + 28 * DAY
    assert run.has(CancelPending)
    run.at(28 * DAY)
    assert run.sent("owner_check_in") and run.state.missed == 0


def test_the_contact_is_asked_only_after_72_hours():
    run = Run().alerting().at(24 * DAY - timedelta(seconds=1))
    assert run.state.phase is Phase.ALERTING and not run.sent("contact_confirm_request")
    run.at(24 * DAY)
    assert run.state.phase is Phase.AWAITING_CONFIRMATION
    assert run.sent("contact_confirm_request") and run.sent("owner_alert")


def test_waiting_never_releases_and_keeps_alerting_and_reminding():
    run = Run().awaiting()
    alerts = reminders = 0
    for h in range(1, 24 * 60 + 1):
        run.at(24 * DAY + h * HOUR)
        alerts += bool(run.sent("owner_alert"))
        reminders += bool(run.sent("contact_confirm_request"))
    assert run.state.phase is Phase.AWAITING_CONFIRMATION
    assert alerts == 60 * 2 and reminders == 30


@pytest.mark.parametrize("offset", [timedelta(0), 8 * DAY, 21 * DAY + HOUR, 24 * DAY - timedelta(seconds=1)])
def test_an_early_confirmation_is_recorded_and_changes_nothing(offset):
    run = Run().at(offset)
    before = run.state
    run.once(offset, run.confirm())
    assert run.state == before
    assert run.has(Ignored) and len(run.actions) == 1
    # It is not remembered either: the grace period ending does not release.
    if run.state.phase is Phase.ALERTING:
        assert run.at(24 * DAY).state.phase is Phase.AWAITING_CONFIRMATION


def test_confirmation_after_the_grace_period_releases_to_every_family_member():
    run = Run().released()
    assert {a.family_id for a in run.actions if isinstance(a, IssueToken)} == {"maya", "sam"}
    assert {n.recipient for n in run.sent("family_release")} == {"maya", "sam"}


def test_confirmation_counts_when_the_tick_that_ends_the_grace_period_is_late():
    run = Run().alerting().at(24 * DAY - HOUR)
    run.once(24 * DAY + timedelta(minutes=30), run.confirm())
    assert run.state.phase is Phase.RELEASED


def test_denial_pauses_for_seven_days_then_starts_a_new_episode():
    run = Run().awaiting()
    old = run.confirm()
    run.at(25 * DAY, run.deny())
    assert run.state.phase is Phase.PAUSED
    assert run.at(26 * DAY, old).state.phase is Phase.PAUSED
    assert run.at(32 * DAY - timedelta(seconds=1)).state.phase is Phase.PAUSED
    run.at(32 * DAY)
    assert run.state.phase is Phase.ALERTING and run.sent("owner_alert")
    assert run.at(35 * DAY - HOUR, run.confirm()).state.phase is Phase.ALERTING
    run.at(35 * DAY)
    assert run.state.phase is Phase.AWAITING_CONFIRMATION
    assert run.once(35 * DAY, run.confirm()).state.phase is Phase.RELEASED


@pytest.mark.parametrize("stage", ["awaiting", "paused"])
def test_the_owner_can_come_back_from_any_waiting_phase(stage):
    run = Run().awaiting()
    if stage == "paused":
        run.at(25 * DAY, run.deny())
    run.at(26 * DAY, OwnerCheckIn())
    assert run.state.phase is Phase.ACTIVE and run.state.missed == 0
    assert not run.has(RevokeTokens)


def test_owner_return_after_release_revokes_and_tells_everyone():
    run = Run().released().at(26 * DAY, OwnerCheckIn())
    assert run.state.phase is Phase.ACTIVE
    assert run.has(RevokeTokens)
    assert {n.recipient for n in run.sent("false_alarm")} == {"maya", "sam", "contact"}


def test_release_is_only_undone_by_the_owner():
    run = Run().released()
    for event in (Tick(), run.deny(), run.confirm()):
        assert run.once(200 * DAY, event).state.phase is Phase.RELEASED


def test_a_late_delivery_still_leaves_the_owner_a_full_cycle():
    run = Run(delivers=False).at(6 * DAY)
    assert run.state.cycle_ends_at == T0 + 7 * DAY
    run.once(6 * DAY, Delivered("owner_check_in", run.state.round))
    assert run.state.cycle_ends_at == T0 + 14 * DAY


def test_a_slightly_late_delivery_stays_on_the_grid():
    run = Run(delivers=False).once(timedelta(minutes=20), Delivered("owner_check_in", 1))
    assert run.state.cycle_ends_at == T0 + 7 * DAY


def test_a_delivery_from_an_earlier_round_changes_nothing():
    run = Run(delivers=False).at(8 * DAY)
    before = run.state
    run.once(8 * DAY, Delivered("owner_check_in", 1))
    assert not run.state.notice_delivered and run.state == before


def test_the_grace_period_starts_when_the_first_alert_is_delivered():
    run = Run().at(21 * DAY - HOUR)
    run.delivers = False
    run.at(23 * DAY)
    assert run.state.phase is Phase.ALERTING and run.state.alert_started_at is None
    run.once(23 * DAY, Delivered("owner_alert", run.state.round))
    assert run.at(26 * DAY - HOUR).state.phase is Phase.ALERTING
    assert run.at(26 * DAY).state.phase is Phase.AWAITING_CONFIRMATION


@pytest.mark.parametrize("stage", ["active", "alerting", "awaiting", "paused"])
def test_a_gap_holds_and_starts_from_zero(stage):
    run = Run().at(10 * DAY) if stage == "active" else Run().awaiting() if stage != "alerting" else Run().alerting()
    if stage == "paused":
        run.at(25 * DAY, run.deny())
    old, last = run.confirm(), run.state.last_tick_at - T0
    run.once(last + 2 * HOUR + timedelta(seconds=1))
    assert run.has(Held) and run.sent("owner_check_in")
    assert run.state.phase is Phase.ACTIVE and run.state.missed == 0
    assert run.has(RevokeTokens) and run.state.alert_started_at is None
    run.once(run.now - T0, old)
    assert run.has(Ignored) and run.state.phase is Phase.ACTIVE


def test_a_gap_of_exactly_two_intervals_is_still_fine():
    assert not Run().at(DAY).once(DAY + 2 * HOUR).has(Held)


def test_a_clock_that_went_back_holds_once():
    run = Run().at(10 * DAY).once(9 * DAY)
    assert run.has(Held)
    assert not run.once(9 * DAY + HOUR).has(Held)


def test_a_hold_does_not_close_an_open_binder():
    run = Run().released().once(60 * DAY)
    assert run.state.phase is Phase.RELEASED and run.actions == []


def test_after_a_hold_three_cycles_and_72_hours_start_over():
    run = Run().alerting().at(23 * DAY).once(23 * DAY + 5 * HOUR)
    first_hold = run.now - T0
    while run.state.phase is not Phase.AWAITING_CONFIRMATION:
        run.at(run.now - T0 + HOUR)
    assert run.now - run.state.alert_started_at == timedelta(hours=72)
    assert run.now - T0 - first_hold >= 24 * DAY - 12 * HOUR


def test_naive_times_are_refused():
    with pytest.raises(ValueError):
        step(CONFIG, Run().state, Tick(), datetime(2027, 1, 4))


def test_times_are_kept_in_utc():
    korea = timezone(timedelta(hours=9))
    state, _ = start(CONFIG, T0.astimezone(korea))
    assert state.cycle_ends_at.utcoffset() == timedelta(0) and state.cycle_ends_at == T0 + 7 * DAY


def test_a_whole_cycle_without_a_delivery_breaks_the_streak():
    run = Run().at(14 * DAY - HOUR)
    run.delivers = False
    run.at(14 * DAY)
    assert run.state.missed == 2 and not run.state.notice_delivered
    run.delivers = True
    assert run.at(21 * DAY).state.missed == 0
    assert run.at(35 * DAY).state.phase is Phase.ACTIVE
    assert run.at(42 * DAY).state.phase is Phase.ALERTING


def test_a_rollback_cannot_reuse_the_same_episode_at_the_same_wall_time():
    run = Run().awaiting()
    stale = run.confirm()
    run.once(timedelta(0))
    assert run.has(Held)
    run.at(24 * DAY, stale)
    assert run.has(Ignored) and run.state.phase is Phase.AWAITING_CONFIRMATION
    run.once(24 * DAY, run.confirm())
    assert run.state.phase is Phase.RELEASED


def test_a_delivery_must_not_mask_a_clock_rollback_before_confirmation():
    run = Run().awaiting()
    run.once(24 * DAY + timedelta(minutes=45), Delivered("owner_alert", 0))
    run.once(24 * DAY + timedelta(minutes=15), Delivered("owner_alert", 0))
    assert run.has(Held)
    assert run.state.missed == 0 and run.state.phase is Phase.ACTIVE
