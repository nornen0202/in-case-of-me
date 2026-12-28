from datetime import timedelta

import pytest

from core.machine import Config
from eval.simulate import run_schedule, simulate, summarize, summarize_restores


def test_a_small_run_is_clean_and_repeatable():
    first = summarize(simulate(16, seed=7))
    assert (first["unsafe_releases"], first["missed_releases"], first["duplicate_deliveries"]) == (0, 0, 0)
    assert first["coverage"]["released"] > 0
    for name in ("repeats_dropped_by_sink", "holds", "restores", "weeks_without_delivery", "tick_gaps"):
        assert first["coverage"][name] > 0, name
    assert first["coverage"]["schedules_where_judge_counts_other_holds"] == 0
    assert summarize(simulate(16, seed=7)) == first


@pytest.mark.parametrize(
    "broken",
    [
        {"grace_period": timedelta(hours=60)},
        {"missed_cycles_to_alert": 2},
        {"cycle": timedelta(days=5)},
        {"tick_interval": timedelta(days=2)},  # so gaps of up to four days are not noticed
    ],
)
def test_the_judge_notices_a_machine_with_weaker_rules(broken):
    config = Config(household_id="simulated", **broken)
    assert any(run_schedule(20261226, i, config).unsafe for i in range(200))


def test_judge_does_not_add_misses_on_opposite_sides_of_an_undelivered_cycle():
    from eval.simulate import Judge, START, CYCLE
    judge = Judge(START)
    for week in range(4):
        now = START + week * CYCLE
        if week:
            judge.issued("owner_check_in", now)
        if week != 2:
            judge.delivered("owner_check_in", now)
    judge.issued("owner_alert", START + 4 * CYCLE)
    assert judge._missed_cycles() == 1


def _fixed_history(monkeypatch, *, copy_hour, restore_hour, answer_hour=None):
    """One disk rewind. The owner type alone cannot predict the actual events."""
    from eval import simulate as sim

    def at(h):
        return sim.START + timedelta(hours=h)

    def trouble(self, rng):
        self.weeks_down, self.no_ticks = set(), []
        self.disk = [(at(copy_hour), sim.CopyDisk(0)), (at(restore_hour), sim.RestoreDisk(0))]

    monkeypatch.setattr(sim, "FAILURE_RATE", 0)
    monkeypatch.setattr(sim.Trouble, "__init__", trouble)
    monkeypatch.setattr(sim.People, "on_owner_message", lambda *a: [])
    monkeypatch.setattr(sim.People, "on_alert", lambda *a: [])
    monkeypatch.setattr(sim.People, "unprompted", lambda self:
                        [] if answer_hour is None else [(at(answer_hour), sim.OwnerCheckIn())])
    monkeypatch.setattr(sim.People, "on_asked", lambda self, now, episode:
                        [(now + timedelta(minutes=10), sim.Answer(True, episode, now))])
    monkeypatch.setattr(sim.People, "__post_init__", lambda self: setattr(self, "owner", "answers_with_probability"))


@pytest.mark.parametrize("hour", [14 * 24 + 1, 22 * 24 + 1])
@pytest.mark.parametrize("answered", [False, True])
def test_m1_delay_is_not_a_missed_release_or_unsafe_release(monkeypatch, hour, answered):
    _fixed_history(monkeypatch, copy_hour=hour, restore_hour=hour + 6,
                   answer_hour=hour + 2 if answered else None)
    outcome = run_schedule(42, 0)
    assert outcome.holds == 1 and outcome.eligible_for_release
    # An actual answer had already reset the streak, even if the disk forgot it.
    assert outcome.released and outcome.released_late_after_hold == (not answered)
    assert not outcome.unreleased_after_hold
    assert not (outcome.missed or outcome.unsafe or outcome.judge_disagrees_on_holds)


def test_m1_reports_a_manual_reopening_separately(monkeypatch):
    _fixed_history(monkeypatch, copy_hour=580, restore_hour=600, answer_hour=590)
    outcome = run_schedule(42, 0)
    assert outcome.reopened_by_restore and outcome.unsafe
    assert outcome.holds == 0 and not outcome.missed


def test_m1_counts_an_ignored_valid_confirmation_for_any_owner_type(monkeypatch):
    from core.engine import Engine
    from core.machine import ContactConfirm

    _fixed_history(monkeypatch, copy_hour=337, restore_hour=343)
    original = Engine.handle

    def drop_confirmation(self, household_id, *events, **kwargs):
        if isinstance(events[0], ContactConfirm):
            return self.load(household_id)[1], []
        return original(self, household_id, *events, **kwargs)

    monkeypatch.setattr(Engine, "handle", drop_confirmation)
    outcome = run_schedule(42, 0)
    assert outcome.missed and outcome.eligible_for_release and not outcome.released


def test_the_study_of_restores_tells_the_two_versions_apart():
    # Schedules in which the owner takes a release back, from the throwaway seed 99.
    indices = (71, 130, 369, 376)
    before = summarize_restores([run_schedule(99, i, restores="without-anchor") for i in indices])
    after = summarize_restores([run_schedule(99, i, restores="with-anchor") for i in indices])
    assert before["main"]["shown_while_closed"] > 0 and before["main"]["released_against_the_rules"] > 0
    assert after["main"] == {"released_against_the_rules": 0, "shown_while_closed": 0, "duplicate_deliveries": 0}
    assert after["known_limit"]["shown_beyond_reach"] > 0  # these four were picked for it
    assert 24 < after["also"]["longest_open_against_the_rules_hours"] <= after["also"]["ticks_open_against_the_rules"] * 2
    assert before["coverage"]["restores"] == after["coverage"]["restores"]


def test_the_study_notices_an_anchor_that_is_not_compared(monkeypatch):
    from core import anchor

    monkeypatch.setattr(anchor, "compare", lambda *a: anchor.Finding.BEHIND)
    outcomes = [run_schedule(99, i, restores="with-anchor") for i in range(120)]
    assert summarize_restores(outcomes)["main"]["shown_while_closed"] > 0
