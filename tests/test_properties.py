"""Hypothesis: no order or timing of events may release the binder too early.

The judge comes from the simulator. It does not read the machine's state; it works from
the messages that were delivered and the events that came in.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from hypothesis import HealthCheck, example, find, given, settings
from hypothesis import strategies as st

from core.machine import (
    CancelPending,
    Config,
    ContactConfirm,
    ContactDeny,
    Delivered,
    Held,
    Notify,
    OwnerCheckIn,
    Phase,
    RevokeTokens,
    Tick,
    start,
    step,
)
from eval.simulate import Judge

T0 = datetime(2027, 1, 4, 9, tzinfo=timezone.utc)
HOUR = timedelta(hours=1)
CONFIG = Config(household_id="h")


@dataclass(frozen=True)
class Pass:
    """Hours go by with the schedule running."""

    hours: int
    delivers: bool = True


@dataclass(frozen=True)
class Jump:
    """Time moves and no tick comes. Negative: the clock went back."""

    by: timedelta


@dataclass(frozen=True)
class Contact:
    confirms: bool
    old_page: bool = False  # answers from a page about the episode before


passes = st.builds(Pass, st.sampled_from([1, 12, 48, 71, 72, 73, 167, 168, 169, 504]), st.sampled_from([True, True, True, False]))
jumps = st.builds(Jump, st.one_of(
    st.sampled_from([HOUR, 2 * HOUR, 2 * HOUR + timedelta(seconds=1), -timedelta(seconds=1)]),
    st.integers(-60, 60 * 24 * 20).map(lambda m: timedelta(minutes=m)),
))
answers = st.builds(Contact, st.sampled_from([True, True, False]), st.sampled_from([False, False, True]))
anything = st.lists(st.one_of(passes, passes, answers, answers, jumps, st.just(OwnerCheckIn())), max_size=14)

# Most histories start with a silent owner, so the random part begins where the
# dangerous decisions are made.
openings = st.sampled_from([[], [Pass(504)], [Pass(504), Pass(71)], [Pass(504), Pass(72)], [Pass(504), Pass(72)]])
histories = st.builds(lambda opening, rest: opening + rest, openings, anything)


def replay(history):
    """Yields (event, state before, state after, actions, judge, answer was valid)."""
    judge, now = Judge(T0), T0
    state, actions = start(CONFIG, now)
    asked: dict[str, datetime] = {}  # episode -> when it began
    delivers = True

    def deliver(state, actions):
        for a in actions:
            if isinstance(a, Notify) and delivers:
                # Right after a return from RELEASED, a gap in the schedule can first show up
                # when the withdrawal message is recorded. Check the new cycle's notice too.
                gap = judge._look_for_gap(now, state.phase is Phase.RELEASED)
                state, more = step(CONFIG, state, Delivered(a.template, a.round), now)
                if gap:
                    assert a.template == "false_alarm"
                    assert [type(x) for x in more] == [Held, RevokeTokens, CancelPending, Notify]
                    assert more[-1].template == "owner_check_in"
                    assert not state.notice_delivered and not state.episode
                    judge.issued(more[-1].template, now)
                    actions.extend(more)
                else:
                    assert more == []
                    judge.delivered(a.template, now)
        return state

    state = deliver(state, actions)
    for item in history:
        if isinstance(item, Jump):
            now += item.by
            continue
        if isinstance(item, Pass):
            delivers = item.delivers
            events = [Tick()] * item.hours
        elif isinstance(item, Contact):
            episodes = ["", *asked]
            episode = episodes[-2] if item.old_page and len(episodes) > 1 else state.episode
            events = [ContactConfirm(episode) if item.confirms else ContactDeny(episode)]
        else:
            events = [item]
        for event in events:
            before, was_released, valid = state, state.phase is Phase.RELEASED, False
            if isinstance(event, Tick):
                now += HOUR
                judge.tick(now, was_released)
            elif isinstance(event, OwnerCheckIn):
                judge.check_in(now, was_released)
            else:
                since = asked.get(event.episode, T0 - HOUR)
                if isinstance(event, ContactConfirm):
                    valid = judge.confirmation(now, since, was_released)
                else:
                    judge.denial(now, since, was_released)
            state, actions = step(CONFIG, state, event, now)
            if state.episode != before.episode:
                asked[state.episode] = now
            for a in actions:
                if isinstance(a, Notify):
                    judge.issued(a.template, now)
            state = deliver(state, actions)
            if not isinstance(event, Tick) or actions:
                yield event, before, state, actions, judge, valid


many = settings(max_examples=250, deadline=None, suppress_health_check=[HealthCheck.too_slow])


@many
@given(histories)
@example([Pass(504), Pass(72), Contact(True), Jump(-timedelta(minutes=1)), OwnerCheckIn()])
def test_released_exactly_when_the_three_conditions_hold(history):
    for event, before, after, _, judge, valid in replay(history):
        if before.phase is not Phase.RELEASED:
            assert (after.phase is Phase.RELEASED) == valid
            if after.phase is Phase.RELEASED:
                assert isinstance(event, ContactConfirm)  # never on a timer
                assert judge.release(after.last_seen_at)


@many
@given(histories)
@example([Pass(504), Pass(72), Contact(True), Jump(2 * HOUR + timedelta(seconds=1)), OwnerCheckIn()])
def test_other_rules_that_always_hold(history):
    seen: set[str] = set()
    holds = 0
    for event, before, after, actions, judge, _ in replay(history):
        # Only the owner leaves RELEASED, and that revokes the links.
        if before.phase is Phase.RELEASED and after.phase is not Phase.RELEASED:
            assert isinstance(event, OwnerCheckIn)
            assert any(isinstance(a, RevokeTokens) for a in actions)
        if isinstance(event, OwnerCheckIn):
            assert after.phase is Phase.ACTIVE and after.missed == 0
        # A hold clears the count, and the judge sees the same holds.
        if any(isinstance(a, Held) for a in actions):
            holds += 1
            assert after.missed == 0 and after.phase is Phase.ACTIVE
        assert holds == judge.holds
        # No idempotency key is used twice, unless the clock itself repeated a moment.
        for a in actions:
            if isinstance(a, Notify):
                assert a.key not in seen
                seen.add(a.key)


def test_the_strategy_does_reach_a_release():
    """Without this, the tests above could pass by never getting there."""
    find(
        histories,
        lambda h: any(after.phase is Phase.RELEASED for _, _, after, _, _, _ in replay(h)),
        settings=settings(max_examples=500, deadline=None, database=None),
    )
