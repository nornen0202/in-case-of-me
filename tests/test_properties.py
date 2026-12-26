"""Hypothesis: no order or timing of events may release the binder too early.

The judge comes from the simulator. It does not read the machine's state; it works from
the messages that went out and the events that came in.
"""

from datetime import datetime, timedelta, timezone

from hypothesis import HealthCheck, find, given, settings
from hypothesis import strategies as st

from core.machine import (
    Config,
    ContactConfirm,
    ContactDeny,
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
from eval.simulate import Judge

T0 = datetime(2027, 1, 4, 9, tzinfo=timezone.utc)
CONFIG = Config(household_id="h")

# Boundaries and their neighbours are where mistakes live, so they are drawn often.
gaps = st.one_of(
    st.sampled_from([12, 24, 48, 72, 168]).map(lambda h: timedelta(hours=h)),
    st.sampled_from([12, 72, 168]).map(lambda h: timedelta(hours=h, seconds=-1)),
    st.integers(0, 60 * 24 * 20).map(lambda m: timedelta(minutes=m)),
)
events = st.sampled_from([Tick(), Tick(), Tick(), Tick(), ContactConfirm(), ContactDeny(), OwnerCheckIn()])
anything = st.lists(st.tuples(gaps, events), max_size=40)

# Purely random histories rarely get past ALERTING. Most of these start with a silent
# owner, so the random part begins where the dangerous decisions are made.
_week, _grace = (timedelta(days=7), Tick()), (timedelta(hours=72), Tick())
openings = st.sampled_from([[], [_week] * 3, [_week] * 3 + [_grace], [_week] * 3 + [_grace]])
histories = st.builds(lambda opening, rest: opening + rest, openings, anything)


def replay(history):
    """Yields (event, now, state before, state after, actions, judge, confirmation was valid)."""
    judge, now = Judge(), T0
    state, _ = start(CONFIG, now)
    judge.notices.append(now)
    for gap, event in history:
        now += gap
        valid = False
        if isinstance(event, OwnerCheckIn):
            judge.saw_check_in(now)
        elif isinstance(event, ContactConfirm):
            valid = judge.saw_confirmation(now)
        elif isinstance(event, ContactDeny) and state.phase is not Phase.RELEASED:
            judge.saw_denial(now)
        before = state
        state, actions = step(CONFIG, state, event, now)
        templates = {a.template for a in actions if isinstance(a, Notify)}
        if "owner_check_in" in templates:
            judge.notices.append(now)
        if "owner_alert" in templates:
            judge.alerts.append(now)
        yield event, now, before, state, actions, judge, valid


many = settings(max_examples=600, deadline=None, suppress_health_check=[HealthCheck.too_slow])


@many
@given(histories)
def test_released_exactly_when_the_three_conditions_hold(history):
    for event, _, before, after, _, judge, valid in replay(history):
        entered = before.phase is not Phase.RELEASED and after.phase is Phase.RELEASED
        if entered:
            assert isinstance(event, ContactConfirm)  # never on a timer
            assert judge.release_is_allowed()
        if valid:
            assert after.phase is Phase.RELEASED


@many
@given(histories)
def test_only_the_owner_leaves_released_and_doing_so_revokes(history):
    for event, _, before, after, actions, _, _ in replay(history):
        if before.phase is Phase.RELEASED and after.phase is not Phase.RELEASED:
            assert isinstance(event, OwnerCheckIn)
            assert any(isinstance(a, RevokeTokens) for a in actions)
        if isinstance(event, OwnerCheckIn):
            assert after.phase is Phase.ACTIVE and after.missed == 0


@many
@given(histories)
def test_idempotency_keys_are_never_reused(history):
    seen: set[str] = set()
    for _, _, _, _, actions, _, _ in replay(history):
        for action in actions:
            if isinstance(action, (Notify, RequestCheckpoint)):
                assert action.key not in seen
                seen.add(action.key)


@many
@given(histories)
def test_next_due_never_hides_work_from_a_sleeping_sprite(history):
    for _, now, _, after, _, _, _ in replay(history):
        due = next_due(CONFIG, after)
        if after.phase is Phase.RELEASED:
            assert due is None
            continue
        just_before = max(now, due - timedelta(seconds=1))
        if just_before < due:
            assert step(CONFIG, after, Tick(), just_before) == (after, [])
        assert step(CONFIG, after, Tick(), max(now, due))[1]


def test_the_strategy_does_reach_a_release():
    """Without this, the tests above could pass by never getting there."""
    find(
        histories,
        lambda h: any(after.phase is Phase.RELEASED for _, _, _, after, _, _, _ in replay(h)),
        settings=settings(max_examples=500, deadline=None, database=None),
    )
