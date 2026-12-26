"""The rules that must not slip, one fixed case each (docs/PROTOCOL.md, Changes, 2026-12-26).

These are apart from the random tests on purpose: each has a name and exact times.
"""

from datetime import datetime, timedelta, timezone

import pytest

from core import ledger
from core.clock import SimulatedClock
from core.engine import Engine, Profile
from core.machine import Config, ContactConfirm, ContactDeny, Held, Ignored, OwnerCheckIn, Phase, Tick
from core.outbox import Dispatcher, Inbox
from core.replay import Replay
from core.store import Store

T0 = datetime(2027, 1, 4, 9, tzinfo=timezone.utc)
HOUR, SECOND = timedelta(hours=1), timedelta(seconds=1)


class House:
    """The real engine and inbox in memory, with a tick every hour."""

    def __init__(self) -> None:
        self.clock = SimulatedClock(T0)
        self.store = Store(":memory:")
        self.engine = Engine(self.store, self.clock)
        self.engine.enrol(Config(household_id="h"), Profile("Evelyn", "Ruth"))
        self.inbox_works = True
        self.deliver()

    def deliver(self):
        if self.inbox_works:
            Dispatcher(self.engine, {"inbox": Inbox(self.engine)}).run_once("h")

    def wait(self, **time):
        Replay(self.engine, "h").tick_until(self.clock.now() + timedelta(**time), self.deliver)
        return self

    def send(self, *events, **options):
        _, actions = self.engine.handle("h", *events, **options)
        self.deliver()
        return actions

    @property
    def state(self):
        return self.engine.load("h")[1]

    def confirm(self):
        return ContactConfirm(self.state.episode)

    def rows(self):
        with self.store.reading() as db:
            return len(ledger.entries(db, "h"))

    def family_link(self):
        return self.engine.active_token("h", "family-1", "family")

    def copy(self):
        with self.store.reading() as db:
            return db.serialize()

    def restore(self, content):
        with self.store.reading() as db:
            db.deserialize(content)


@pytest.fixture
def house():
    house = House()
    yield house
    house.store.close()


def test_an_undelivered_cycle_between_missed_ones_starts_the_count_again(house):
    house.wait(days=7, hours=-1)
    house.inbox_works = False  # the request at day 7 stays in the outbox for that whole cycle
    house.wait(days=7, hours=1)
    assert house.state.missed == 0
    house.inbox_works = True
    house.deliver()
    house.wait(days=20)
    assert house.state.phase is Phase.ACTIVE


def test_a_confirmation_counts_at_72_00_00_and_not_at_71_59_59(house):
    house.wait(days=21)
    assert house.state.phase is Phase.ALERTING
    alerted = house.state.alert_started_at
    house.wait(hours=71)
    house.clock.advance(alerted + timedelta(hours=72) - SECOND - house.clock.now())
    actions = house.send(house.confirm())
    assert [a.reason for a in actions if isinstance(a, Ignored)] == ["the grace period has not ended"]
    assert house.state.phase is Phase.ALERTING
    house.clock.advance(SECOND)
    assert house.clock.now() - alerted == timedelta(hours=72)
    house.send(house.confirm())
    assert house.state.phase is Phase.RELEASED


@pytest.mark.parametrize("owner_first", [True, False])
def test_the_owner_wins_when_both_answer_at_the_same_moment(house, owner_first):
    house.wait(days=24)
    both = [OwnerCheckIn(), house.confirm()]
    house.send(*(both if owner_first else both[::-1]))
    assert house.state.phase is Phase.ACTIVE and house.family_link() is None


def test_a_confirmation_from_an_earlier_episode_is_refused(house):
    house.wait(days=24)
    earlier = house.confirm()
    house.send(OwnerCheckIn())
    house.wait(days=32)
    assert house.state.phase is Phase.AWAITING_CONFIRMATION and house.state.episode != earlier.episode
    actions = house.send(earlier)
    assert [a.reason for a in actions if isinstance(a, Ignored)] == ["this answer belongs to another episode"]
    assert house.state.phase is Phase.AWAITING_CONFIRMATION and house.family_link() is None


@pytest.mark.parametrize("answer", [ContactConfirm, ContactDeny])
def test_the_same_request_twice_changes_state_and_ledger_once(house, answer):
    house.wait(days=24)
    event = answer(house.state.episode)
    house.send(event, request_id="form-1")
    after, rows = house.state, house.rows()
    assert after.phase in (Phase.RELEASED, Phase.PAUSED)
    assert house.send(event, request_id="form-1") == []
    assert (house.state, house.rows()) == (after, rows)


@pytest.mark.parametrize("days, phase", [(14, Phase.ACTIVE), (22, Phase.ALERTING), (24, Phase.AWAITING_CONFIRMATION)])
def test_the_first_tick_after_a_restore_holds_and_forgets(house, days, phase):
    """The owner answers after the copy was made. The restore erases that answer."""
    house.wait(days=days)
    assert house.state.phase is phase
    copy, confirmation = house.copy(), house.confirm()
    house.send(OwnerCheckIn())
    house.wait(days=2)
    house.restore(copy)
    actions = house.send(Tick())
    assert any(isinstance(a, Held) for a in actions)
    assert (house.state.phase, house.state.missed) == (Phase.ACTIVE, 0)
    house.wait(hours=73)
    house.send(confirmation)
    assert house.state.phase is Phase.ACTIVE and house.family_link() is None
    house.wait(days=14)  # one unanswered cycle, as in the case that was found, is not enough
    assert house.state.phase is Phase.ACTIVE


def test_the_count_does_not_rise_after_the_schedule_skipped_runs(house):
    house.wait(days=14)
    assert house.state.missed == 2
    house.clock.advance(timedelta(days=7))  # the cycle ended in here, unseen
    house.send(Tick())
    assert house.state.missed == 0 and house.state.phase is Phase.ACTIVE
