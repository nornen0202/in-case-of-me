import argparse
import json
import re
import shlex
import shutil
import subprocess
import sys

import pytest

from ops import deploy, verify_platform as vp
from ops.deploy import SERVED, service_environment, tick_command


def dry_steps(check):
    options = argparse.Namespace(samples=10, idle_seconds=30, providers=["box"], model_provider="openrouter", model=None)
    run = vp.Runner("fly", "ORG", "icm-main", dry=True, options=options)
    vp.CHECKS[check](run)
    return run.steps


def test_every_check_has_a_plan_and_none_keeps_the_sprite_awake():
    assert list(vp.CHECKS) == list(vp.TITLES) == [f"V{n}" for n in range(1, 11)]
    for check in vp.CHECKS:
        commands = [s.command for s in dry_steps(check)]
        assert commands and not any("no-auto-idle" in c or "keep-awake" in c for c in commands)


def test_the_spend_limit_is_set_right_after_creating_the_sprite():
    commands = [s.command for s in dry_steps("V1")]
    created = next(i for i, c in enumerate(commands) if "sprites create" in c)
    assert "spend-limit set icm-main 0.80" in commands[created + 1]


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


def test_ids_and_this_computers_folders_are_blanked_out():
    assert vp.redact("ID:         nAbC123xyz\nStatus: running") == "ID:         [id]\nStatus: running"
    assert vp.redact("12-0a1b2c3d-0000-1111-2222-0a1b2c3d4e5f") == "[org id]"
    shown = vp.redact(f"push {vp.ROOT / 'ops' / 'x.py'} and {vp.Path.home() / 'y'}")
    assert str(vp.ROOT) not in shown and str(vp.Path.home()) not in shown and "x.py" in shown


def test_no_tracked_file_names_the_host_of_the_index():
    """Its first part holds the id of the Pinecone project."""
    host = ".".join(["an-index-a1b2c3d", "svc", "aped-0000-abcd", "pinecone", "io"])
    assert vp.redact(f'"host":"{host}"') == '"host":"[index host]"'
    listed = subprocess.run(["git", "ls-files", "-z"], cwd=vp.ROOT, capture_output=True, check=True).stdout
    names = [vp.ROOT / name for name in listed.decode().split("\0") if name]
    host_name = re.compile(rb"[\w-]+\.svc\.[\w.-]+\.pinecone\.io")
    assert len(names) > 100 and not [f.name for f in names if f.exists() and host_name.search(f.read_bytes())]


def test_the_example_settings_are_names_without_values():
    lines = (vp.ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
    names = [line for line in lines if line and not line.startswith("#")]
    assert names and all(re.fullmatch(r"ICM_[A-Z_]+=", name) for name in names)
    code = "".join((vp.ROOT / f).read_text(encoding="utf-8") for f in ("app/settings.py", "gateway/client.py", "ops/deploy.py"))
    assert all(name[:-1] in code or name.startswith("ICM_CONNECTION_") for name in names)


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


def test_only_the_tick_gets_the_model_connection():
    connections = {"ICM_CONNECTION_PINECONE": "pine-1", "ICM_CONNECTION_OPENROUTER": "open-1", "OTHER": "private"}
    web, command = service_environment("https://here.example", connections), tick_command(connections)
    assert "pine-1" in web.values() and "open-1" not in web.values() and "private" not in web.values()
    assert "pine-1" in command and "open-1" in command and "private" not in command
    words = shlex.split(command)
    assert words[-3:] == ["-m", "app.manage", "tick"] and "ICM_DATA_DIR=/home/sprite/icm-data" in words
    assert any(w.startswith("ICM_GATEWAY_URL_TEMPLATE=http://sprite.internal/") and "{path}" in w for w in words)
    assert "ICM_GATEWAY_URL_TEMPLATE" not in service_environment("", {}) and "GATEWAY" not in tick_command({})


def test_the_deployed_files_are_enough_and_hold_no_expected_answers(tmp_path):
    listed = subprocess.run(
        ["git", "ls-files", "--", *SERVED], cwd=vp.ROOT, capture_output=True, text=True, check=True
    ).stdout.split()
    assert not [f for f in listed if f.startswith((".", "data", "eval", "tests", "docs"))]
    for name in listed:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(vp.ROOT / name, tmp_path / name)
        assert b"required_facts" not in (tmp_path / name).read_bytes()
    code = "import app.main, app.manage, ops.prepare_synthetic"
    done = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, capture_output=True, text=True, timeout=180)
    assert done.returncode == 0, done.stderr


def test_a_forgotten_anchor_connection_stops_the_deployment():
    with pytest.raises(SystemExit, match="ICM_CONNECTION_PINECONE"):
        deploy.check_connections({}, without_anchor=False)
    deploy.check_connections({}, without_anchor=True)
    deploy.check_connections({"ICM_CONNECTION_PINECONE": "example-a"}, without_anchor=False)
