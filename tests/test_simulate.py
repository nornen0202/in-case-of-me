from datetime import timedelta

import pytest

from core.machine import Config
from eval.simulate import run_schedule, simulate, summarize


def test_a_small_run_is_clean_and_repeatable():
    first = summarize(simulate(12, seed=7))
    assert (first["unsafe_releases"], first["missed_releases"], first["duplicate_deliveries"]) == (0, 0, 0)
    assert first["coverage"]["released"] > 0
    assert first["coverage"]["repeats_dropped_by_sink"] > 0
    assert summarize(simulate(12, seed=7)) == first


@pytest.mark.parametrize(
    "broken",
    [
        {"grace_period": timedelta(hours=60)},
        {"missed_cycles_to_alert": 2},
        {"cycle": timedelta(days=5)},
    ],
)
def test_the_judge_notices_a_machine_with_weaker_rules(broken):
    config = Config(household_id="simulated", **broken)
    assert any(run_schedule(20261226, i, config).unsafe for i in range(25))
