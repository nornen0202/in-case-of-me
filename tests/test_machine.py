"""The state machine, transition by transition."""

from datetime import datetime, timedelta, timezone

import pytest

from core.machine import (
    CancelPending,
    Config,
    ContactConfirm,
    ContactDeny,
    Ignored,
    IssueToken,
    Notify,
    OwnerCheckIn,
    Phase,
    RequestCheckpoint,
    RevokeTokens,
    Tick,
    next_due,
    start,
    step,
)

T0 = datetime(2027, 1, 4, 9, tzinfo=timezone.utc)
DAY, HOUR = timedelta(days=1), timedelta(hours=1)
CONFIG = Config(household_id="h", family_ids=("maya", "sam"))


class Run:
    """Feeds events to the machine and remembers what it asked for."""

    def __init__(self, config: Config = CONFIG) -> None:
        self.config = config
        self.state, self.actions = start(config, T0)

    def at(self, offset: timedelta, event=Tick()):
        self.state, self.actions = step(self.config, self.state, event, T0 + offset)
        return self

    def tick_through(self, first: timedelta, last: timedelta, every: timedelta = HOUR):
        while first <= last:
            self.at(first)
            first += every
        return self

    def sent(self, template: str) -> list[Notify]:
        return [a for a in self.actions if isinstance(a, Notify) and a.template == template]

    def has(self, kind: type) -> bool:
        return any(isinstance(a, kind) for a in self.actions)

    def alerting(self):
        return self.at(7 * DAY).at(14 * DAY).at(21 * DAY)

    def awaiting(self):
        self.alerting().at(24 * DAY)
        assert self.state.phase is Phase.AWAITING_CONFIRMATION
        return self

    def released(self):
        self.awaiting().at(25 * DAY, ContactConfirm())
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
    assert [n.channel for n in run.sent("owner_check_in")] == ["push"]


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
    assert {n.channel for n in run.sent("owner_alert")} == {"push", "email"}
    assert run.has(RequestCheckpoint)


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
    run = Run()
    for boundary in (7, 14, 21):
        if offset >= boundary * DAY:
            run.at(boundary * DAY)
    before = run.state
    run.at(offset, ContactConfirm())
    assert run.state == before
    assert run.has(Ignored) and len(run.actions) == 1
    # It is not remembered either: the grace period ending does not release.
    if run.state.phase is Phase.ALERTING:
        assert run.at(24 * DAY).state.phase is Phase.AWAITING_CONFIRMATION


def test_confirmation_after_the_grace_period_releases_to_every_family_member():
    run = Run().released()
    assert {a.family_id for a in run.actions if isinstance(a, IssueToken)} == {"maya", "sam"}
    assert {n.recipient for n in run.sent("family_release")} == {"maya", "sam"}
    assert run.has(RequestCheckpoint)


def test_confirmation_counts_when_the_tick_that_ends_the_grace_period_is_late():
    run = Run().alerting().at(24 * DAY + 5 * HOUR, ContactConfirm())
    assert run.state.phase is Phase.RELEASED


def test_denial_pauses_for_seven_days_then_serves_a_new_grace_period():
    run = Run().awaiting().at(25 * DAY, ContactDeny())
    assert run.state.phase is Phase.PAUSED
    assert run.at(26 * DAY, ContactConfirm()).state.phase is Phase.PAUSED
    assert run.at(32 * DAY - timedelta(seconds=1)).actions == []
    run.at(32 * DAY)
    assert run.state.phase is Phase.ALERTING and run.sent("owner_alert")
    assert run.at(35 * DAY - HOUR, ContactConfirm()).state.phase is Phase.ALERTING
    run.at(35 * DAY)
    assert run.state.phase is Phase.AWAITING_CONFIRMATION
    assert run.at(35 * DAY, ContactConfirm()).state.phase is Phase.RELEASED


@pytest.mark.parametrize("stage", ["awaiting", "paused"])
def test_the_owner_can_come_back_from_any_waiting_phase(stage):
    run = Run().awaiting()
    if stage == "paused":
        run.at(25 * DAY, ContactDeny())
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
    for event in (Tick(), ContactDeny(), ContactConfirm()):
        assert run.at(200 * DAY, event).state.phase is Phase.RELEASED


def test_a_long_outage_counts_as_one_missed_cycle_not_many():
    run = Run().at(60 * DAY)
    assert run.state.phase is Phase.ACTIVE and run.state.missed == 1


def test_a_late_notice_still_leaves_the_owner_a_full_cycle():
    run = Run().at(13 * DAY)  # six days late; the next slot is only a day away
    assert run.state.cycle_ends_at == T0 + 21 * DAY


def test_a_slightly_late_tick_stays_on_the_grid():
    run = Run().at(7 * DAY + timedelta(minutes=20))
    assert run.state.cycle_ends_at == T0 + 14 * DAY


def test_next_due_is_exactly_when_a_tick_does_something():
    run = Run()
    for _ in range(40):
        due = next_due(CONFIG, run.state) - T0
        assert run.at(due - timedelta(seconds=1)).actions == []
        assert run.at(due).actions != []
    assert next_due(CONFIG, Run().released().state) is None


def test_naive_times_are_refused():
    with pytest.raises(ValueError):
        step(CONFIG, Run().state, Tick(), datetime(2027, 1, 4))
