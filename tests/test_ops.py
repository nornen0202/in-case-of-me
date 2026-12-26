import argparse
import json

import pytest

from ops import verify_platform as vp


def dry_steps(check):
    options = argparse.Namespace(samples=10, idle_seconds=30, providers=["box"], model_provider="openrouter", model=None)
    run = vp.Runner("fly", "ORG", "icm-main", dry=True, options=options)
    vp.CHECKS[check](run)
    return run.steps


def test_every_check_has_a_plan_and_none_keeps_the_sprite_awake():
    assert list(vp.CHECKS) == list(vp.TITLES) == [f"V{n}" for n in range(1, 9)]
    for check in vp.CHECKS:
        commands = [s.command for s in dry_steps(check)]
        assert commands and not any("no-auto-idle" in c or "keep-awake" in c for c in commands)


def test_the_spend_limit_is_set_right_after_creating_the_sprite():
    commands = [s.command for s in dry_steps("V1")]
    created = next(i for i, c in enumerate(commands) if "sprites create" in c)
    assert "spend-limit set icm-main 3" in commands[created + 1]


def test_the_test_schedule_is_always_deleted():
    assert any("automations delete" in s.command for s in dry_steps("V4"))


@pytest.mark.parametrize(
    "secret",
    ["fm2_lJPECAAAAAAAB+x/y=", "FlyV1 fm2_abc,fm2_def", "sk-or-v1-0123abcd", "conn_gh789abc012",
     "someone@example.com", "Bearer abcdefghijklmnop1234"],
)
def test_secrets_are_blanked_out(secret):
    shown = vp.redact(f"before {secret} after at my-org", "my-org")
    assert secret not in shown and secret.split("_")[-1] not in shown
    assert shown.startswith("before") and shown.endswith("ORG")


def test_wake_summary_leaves_out_requests_that_found_it_awake():
    def sample(seconds, before="suspended", failed=False):
        return {"seconds": seconds, "status_before": before, "failed": failed}

    summary = vp.summarize_wakes([sample(1.0), sample(3.0), sample(0.1, "running"), sample(9.0, failed=True)])
    assert summary == {"requests": 4, "sent_while_asleep": 3, "failed": 1, "median_seconds": 2.0, "max_seconds": 3.0}


def test_records_render_and_a_new_run_clears_the_verdict(tmp_path, monkeypatch):
    monkeypatch.setattr(vp, "SAVED", tmp_path)
    vp.save("V2", [vp.Step("python", "fly sprites exec", 0, 1.5, "Python 3.13")], None)
    path = tmp_path / "V2.json"
    record = json.loads(path.read_text())
    record.update(verdict="works", note="Fine.")
    path.write_text(json.dumps(record))
    assert "| works | Fine. |" in vp.render() and "Python 3.13" in vp.render()
    vp.save("V2", [], "stopped: x")
    assert "ran, not judged yet" in vp.render() and "Earlier runs" in vp.render()
