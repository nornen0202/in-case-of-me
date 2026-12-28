"""Runs the platform checks V1 to V9 and writes docs/platform-verification.md.

    python -m ops.verify_platform plan                       show every command, run nothing
    python -m ops.verify_platform run V1 --org ORG           run one check
    python -m ops.verify_platform note V1 works "One line."  record the verdict
    python -m ops.verify_platform render                     rebuild the document

The commands come from docs.fly.io (Sprites 2 pages) and `fly sprites ... --help` of
flyctl 0.5.42. Each result is saved in ops/verification/ with keys, tokens, email
addresses and the organization's name blanked out. A verdict is never set by the script.

Signing up, logging in, adding a card and connecting accounts are done by a person first.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

ROOT = Path(__file__).parent.parent
SAVED = ROOT / "ops" / "verification"
DOCUMENT = ROOT / "docs" / "platform-verification.md"
SPEND_LIMIT_DOLLARS = "0.80"
MAX_OUTPUT = 1500

TITLES = {
    "V1": "flyctl on Windows, and creating the Sprite on the Free plan",
    "V2": "Python and tools inside the Sprite",
    "V3": "Service, public address and wake time (M3)",
    "V4": "Scheduled run on a sleeping Sprite",
    "V5": "Checkpoints: time to create and restore, and creating one from inside",
    "V6": "Connectors: Box, Pinecone, Deepgram",
    "V7": "Model connector",
    "V8": "Spend limit, sleeping when idle, and reading the usage",
    "V9": "The end of the ledger kept in Pinecone: times, and what a tick costs with it",
    "V10": "Reading from inside how long the Sprite has slept",
}
VERDICTS = ("works", "partly", "fails", "not run")

_SECRETS = [
    (re.compile(r"\b(fm\d_|FlyV1 |fo1_|sk-|pcsk_)[\w\-+/=,.]+"), "[token]"),
    (re.compile(r"(?i)(bearer|token|authorization:)\s+[\w\-+/=.]{16,}"), r"\1 [token]"),
    (re.compile(r"\bconn_\w+"), "[connection id]"),
    (re.compile(r"(ICM_CONNECTION_\w+\W{1,6})[\w-]{8,}"), r"\1[connection id]"),
    (re.compile(r"(/v1/gateway/[\w-]+/)[\w-]{16,}"), r"\1[connection id]"),
    (re.compile(r'("(?:id|connection_id)"\s*:\s*")[\w-]{16,}"'), r'\1[id]"'),
    (re.compile(r"\b[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}\b"), "[uuid]"),
    (re.compile(r"\b\d+-\[uuid\]"), "[org id]"),
    (re.compile(r"(?m)^(ID:\s+)\S+"), r"\1[id]"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+"), "[email]"),
    (re.compile(r"[\w-]+\.svc\.[\w.-]+\.pinecone\.io"), "[index host]"),  # the name holds the project's id
]


def redact(text: str, org: str = "") -> str:
    """Also blanks out anything listed in ICM_HIDE (comma-separated), such as display names."""
    # This computer's folders say who works on it. Keep only the part inside the repository.
    text = text.replace(str(ROOT) + os.sep, "").replace(ROOT.as_posix() + "/", "").replace(str(Path.home()), "~")
    for pattern, replacement in _SECRETS:
        text = pattern.sub(replacement, text)
    for private in filter(None, os.environ.get("ICM_HIDE", "").split(",")):
        text = text.replace(private, "[hidden]")
    return re.sub(rf"\b{re.escape(org)}\b", "ORG", text) if org else text


@dataclass
class Step:
    what: str
    command: str
    exit_code: int | None = None
    seconds: float | None = None
    output: str = ""


class Runner:
    def __init__(self, fly: str, org: str, sprite: str, *, dry: bool, options: argparse.Namespace) -> None:
        self.fly, self.org, self.sprite, self.dry, self.options = fly, org, sprite, dry, options
        self.steps: list[Step] = []

    def sprites(self, what: str, *args: str, timeout: float = 300, must_work: bool = False) -> str:
        """Run `fly sprites ARGS`. Returns the raw output; the saved copy is redacted."""
        head, tail = (args[: args.index("--")], args[args.index("--") :]) if "--" in args else (args, ())
        return self.command(
            what, [self.fly, "sprites", *head, "-o", self.org, *tail], timeout=timeout, must_work=must_work
        )

    def inside(self, what: str, script: str, timeout: float = 300) -> str:
        return self.sprites(what, "exec", "-s", self.sprite, "--", "sh", "-lc", script, timeout=timeout)

    def command(self, what: str, argv: list[str], *, timeout: float = 300, must_work: bool = False) -> str:
        shown = shlex.join(["fly" if a == self.fly else a for a in argv])
        step = Step(what, redact(shown, self.org))
        self.steps.append(step)
        if self.dry:
            return ""
        print(f"- {what}", flush=True)
        began = time.perf_counter()
        try:
            done = subprocess.run(
                argv, capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL, encoding="utf-8",
                errors="replace", env={**os.environ, "FLY_NO_PROMPT": "1"},
            )
            step.exit_code, raw = done.returncode, (done.stdout + done.stderr).strip()
        except subprocess.TimeoutExpired:
            raw = f"no answer within {timeout:.0f} seconds"
        except FileNotFoundError:
            raise SystemExit(f"{self.fly} was not found. Pass --fly PATH.") from None
        step.seconds = round(time.perf_counter() - began, 2)
        step.output = redact(raw, self.org)[:MAX_OUTPUT]
        if must_work and step.exit_code != 0:
            raise StopCheck(f"stopped: {what} did not succeed")
        return raw

    def observe(self, what: str, output: str) -> None:
        if not self.dry:
            print(f"- {what}: {output}", flush=True)
        self.steps.append(Step(what, "(measured by the script)", output=redact(output, self.org)))

    def status(self) -> str:
        """Reading the status does not wake the Sprite."""
        raw = subprocess.run(
            [self.fly, "sprites", "info", "--json", "-s", self.sprite, "-o", self.org],
            capture_output=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, timeout=60,
        ).stdout
        found = re.search(r'"status"\s*:\s*"(\w+)"', raw)
        return found.group(1) if found else "unknown"


class StopCheck(RuntimeError):
    pass


# --- The checks -----------------------------------------------------------


def v1(run: Runner) -> None:
    run.command("flyctl version (0.5.34 or later is needed)", [run.fly, "version"], must_work=True)
    run.sprites("list Sprites", "list", must_work=True)
    run.sprites("create the Sprite", "create", run.sprite, "--skip-console", must_work=True)
    # Straight after creating it, before anything else runs.
    run.sprites("set the spend limit", "spend-limit", "set", run.sprite, SPEND_LIMIT_DOLLARS, must_work=True)
    run.sprites("show it", "info", run.sprite)


def v2(run: Runner) -> None:
    run.inside("system and Python", "cat /etc/os-release | head -3; nproc; free -m | head -2; python3 --version; which -a python3 uv pip pip3")
    run.inside("tools that come with it", "for t in git curl jq sqlite3 ffmpeg node gcc sprite-env; do command -v $t || echo \"no $t\"; done")
    run.inside("virtual environment and packages", "cd /tmp && python3 -m venv probe && time probe/bin/pip install -q fastapi uvicorn && probe/bin/python -c 'import fastapi, sqlite3; print(fastapi.__version__, sqlite3.sqlite_version)'; rm -rf /tmp/probe")
    run.inside("the clock", "date -u +%FT%TZ")


def v3(run: Runner) -> None:
    """Needs `python -m ops.deploy` first. 20 waits of at least 90 seconds: about half an hour."""
    run.sprites("service status", "services", "status", run.sprite, "http")
    shown = run.sprites("address", "url", run.sprite)
    if run.dry:
        run.observe("wake time", "10 GET /healthz and 10 POST /demo/restart, each after idle timeout + 60 s asleep")
        return
    url = re.search(r"https://[\w.-]+\.sprites\.app", shown)
    if not url:
        raise StopCheck("no address in the output")
    samples = []
    for number in range(run.options.samples * 2):
        method, path = ("GET", "/healthz") if number % 2 == 0 else ("POST", "/demo/restart")
        time.sleep(run.options.idle_seconds + 60)
        # A new connection each time, as a visitor would make. Building the client reads
        # certificates for a second or two, which has nothing to do with the Sprite.
        client = httpx.Client(timeout=120, follow_redirects=False)
        before = run.status()
        began = time.perf_counter()
        try:
            reply = client.request(method, url.group(0) + path)
            code, failed = str(reply.status_code), reply.status_code >= 400
        except httpx.HTTPError as error:
            code, failed = type(error).__name__, True
        seconds = round(time.perf_counter() - began, 3)
        samples.append({"method": method, "status_before": before, "seconds": seconds, "result": code, "failed": failed})
        print(f"  {samples[-1]}", flush=True)
    for method in ("GET", "POST"):
        mine = [s for s in samples if s["method"] == method]
        run.observe(f"wake time, {method}", json.dumps(summarize_wakes(mine)))
    run.observe("every sample", json.dumps(samples))


def summarize_wakes(samples: list[dict]) -> dict:
    """M3: median, maximum and failures. A request that found the Sprite awake is not a wake."""
    asleep = [s for s in samples if s["status_before"] not in ("running", "unknown")]
    times = sorted(s["seconds"] for s in asleep if not s["failed"])
    middle = len(times) // 2
    median = None if not times else times[middle] if len(times) % 2 else (times[middle - 1] + times[middle]) / 2
    return {
        "requests": len(samples),
        "sent_while_asleep": len(asleep),
        "failed": sum(s["failed"] for s in samples),
        "median_seconds": None if median is None else round(median, 3),
        "max_seconds": times[-1] if times else None,
    }


def v4(run: Runner) -> None:
    name, log = "icm-verify", "/home/sprite/icm-verify.log"
    due = datetime.now(timezone.utc).replace(second=0, microsecond=0) + timedelta(minutes=3)
    argv = ("--", "/bin/sh", "-c", f"date -u +%FT%TZ >> {log}")
    try:
        run.sprites("create a one-off schedule", "automations", "create", run.sprite, name, "--cron",
                    f"{due.minute} {due.hour} {due.day} {due.month} *", "--exec", "--after", "sleep_if_woken",
                    "--timeout", "1m", *argv, must_work=True)
        run.sprites("put the Sprite to sleep", "suspend", run.sprite)
        if not run.dry:
            run.observe("status before the run", run.status())
            time.sleep(max(0.0, (due - datetime.now(timezone.utc)).total_seconds()) + 45)
        run.sprites("what the schedule recorded", "automations", "get", run.sprite, name)
        if not run.dry:
            run.observe("status after the run", run.status())
        run.inside(f"the log (due {due:%H:%M} UTC)", f"cat {log}; rm -f {log}")
    finally:
        run.sprites("delete the test schedule", "automations", "delete", run.sprite, name, "--yes")
        run.sprites("nothing left", "automations", "list", run.sprite)


def v5(run: Runner) -> None:
    """Restores a checkpoint. Run it before there is anything on the Sprite worth keeping."""
    marker = "/home/sprite/icm-marker"
    run.inside("write a marker", f"echo before > {marker}")
    created = run.sprites("create a checkpoint", "checkpoint", "create", "-s", run.sprite, "--comment", "icm verify", "--json")
    found = re.search(r'"(?:id|version_id|checkpoint_id)"\s*:\s*"(v\d+)"', created) or re.search(r"\b(v\d+)\b", created)
    run.inside("change the marker", f"echo after > {marker}")
    if run.dry or found:
        version = found.group(1) if found else "vN"
        run.sprites("restore it", "restore", "-s", run.sprite, "--yes", version)
        run.inside("the marker should say 'before'", f"cat {marker}; rm -f {marker}")
    run.inside("create one from inside, over exec", "time sprite-env checkpoints create --comment 'from exec'")
    run.inside(
        "create one from inside, as a service",
        "sprite-env service register icm-checkpoint --restart never -- sprite-env checkpoints create --comment 'from a service';"
        " sleep 15; sprite-env service logs icm-checkpoint | tail -5; sprite-env service delete icm-checkpoint",
    )
    run.sprites("list checkpoints", "checkpoint", "list", "-s", run.sprite)


def _push_probe(run: Runner) -> None:
    run.sprites("copy the probe", "file", "push", "-s", run.sprite,
                str(ROOT / "ops" / "probe_connectors.py"), "/tmp/probe_connectors.py", must_work=True)


def v6(run: Runner) -> None:
    for provider in ("box", "pinecone", "deepgram"):
        run.sprites(f"find {provider}", "connectors", "find", provider, "-s", run.sprite)
    _push_probe(run)
    for provider in run.options.providers:
        run.inside(f"probe {provider}", f"python3 /tmp/probe_connectors.py {provider}")


def v7(run: Runner) -> None:
    provider, model = run.options.model_provider, run.options.model or "MODEL"
    if not run.dry and not run.options.model:
        raise StopCheck("pass --model; the project lead chooses it")
    run.sprites(f"find {provider}", "connectors", "find", provider, "-s", run.sprite)
    _push_probe(run)
    run.inside("one short model call", f"python3 /tmp/probe_connectors.py model {provider} {model}")


def v8(run: Runner) -> None:
    run.sprites("spend limit and this month's spend", "spend-limit", run.sprite)
    run.sprites("idle settings", "config", run.sprite)
    run.inside("touch it", "true")
    if not run.dry:
        began, seen = time.perf_counter(), []
        while time.perf_counter() - began < 90:
            seen.append(f"{time.perf_counter() - began:.0f}s {run.status()}")
            if not seen[-1].endswith(("running", "unknown")):
                break
            time.sleep(5)
        run.observe("status after the last use", ", ".join(seen))
    run.sprites("recorded usage", "usage", run.sprite, "--json")


def v9(run: Runner) -> None:
    """Needs `python -m ops.deploy` first. Works on a copy of the data and a namespace of its own."""
    run.sprites("copy the probe", "file", "push", "-s", run.sprite,
                str(ROOT / "ops" / "probe_anchor.py"), "/tmp/probe_anchor.py", must_work=True)
    connection = os.environ.get("ICM_CONNECTION_PINECONE", "")
    if not run.dry and not connection:
        raise StopCheck("set ICM_CONNECTION_PINECONE")
    run.inside("10 writes and reads, and 10 ticks with and without it",
               f"cd /home/sprite/icm && ICM_CONNECTION_PINECONE={connection or 'ID'} PYTHONPATH=."
               " /home/sprite/icm-venv/bin/python /tmp/probe_anchor.py; sudo rm -f /tmp/probe_anchor.py")


def v10(run: Runner) -> None:
    clocks = ("python3 -c 'import time; print(*(f\"{n} {time.clock_gettime(getattr(time, n)):.2f}\" for n in"
              " (\"CLOCK_REALTIME\", \"CLOCK_MONOTONIC\", \"CLOCK_BOOTTIME\")), sep=\", \")'")
    run.inside("the clocks, awake", clocks)
    run.inside("the clocks, still awake", clocks)
    if not run.dry:
        time.sleep(110)
        run.observe("before the next command", run.status())
    run.inside("the clocks, after a sleep", clocks)


CHECKS: dict[str, Callable[[Runner], None]] = {
    "V1": v1, "V2": v2, "V3": v3, "V4": v4, "V5": v5, "V6": v6, "V7": v7, "V8": v8, "V9": v9,
    "V10": v10,
}


# --- Saving and rendering -------------------------------------------------


def save(check: str, steps: list[Step], stopped: str | None) -> None:
    SAVED.mkdir(parents=True, exist_ok=True)
    path = SAVED / f"{check}.json"
    previous = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    record = {
        "check": check,
        "ran_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "stopped": stopped,
        "verdict": "not run",  # a new run needs a new verdict
        "note": "",
        "earlier_runs": previous.get("earlier_runs", []) + ([previous["ran_at"]] if previous else []),
        "steps": [asdict(step) for step in steps],
    }
    path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8", newline="\n")


def render() -> str:
    lines = [
        "# Platform verification",
        "",
        "What we tried on Fly.io Sprites 2, what we ran and what came back. Generated by",
        "`python -m ops.verify_platform render` from the records in `ops/verification/`. Keys, tokens,",
        "email addresses, ids and the organization's name are blanked out.",
        "",
        "| Check | Subject | Result | Note |",
        "| --- | --- | --- | --- |",
    ]
    records = {}
    for check, title in TITLES.items():
        path = SAVED / f"{check}.json"
        record = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
        records[check] = record
        verdict = record["verdict"] if record else "not run"
        if record and verdict == "not run":
            verdict = "ran, not judged yet"
        lines.append(f"| {check} | {title} | {verdict} | {record['note'] if record else ''} |")
    for check, record in records.items():
        if not record:
            continue
        lines += ["", f"## {check}. {TITLES[check]}", "", f"Run at {record['ran_at']}."]
        if record["earlier_runs"]:
            lines.append(f"Earlier runs: {', '.join(record['earlier_runs'])}.")
        if record["stopped"]:
            lines.append(f"**{record['stopped']}**")
        for step in record["steps"]:
            timing = "" if step["seconds"] is None else f" (exit {step['exit_code']}, {step['seconds']} s)"
            lines += ["", f"**{step['what']}**{timing}", "", "```text", f"$ {step['command']}"]
            lines += [re.sub(r"[ \t]+$", "", step["output"].replace("```", "'''"), flags=re.M)] if step["output"] else []
            lines.append("```")
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description="Platform checks V1 to V9")
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("plan")
    runner = commands.add_parser("run")
    runner.add_argument("check", choices=TITLES)
    runner.add_argument("--org", required=True)
    runner.add_argument("--sprite", default="icm-main")
    runner.add_argument("--fly", default="fly", help="path to flyctl")
    runner.add_argument("--samples", type=int, default=10, help="V3: requests of each kind (M3 says 10)")
    runner.add_argument("--idle-seconds", type=int, default=30, help="V3: the Sprite's idle timeout")
    runner.add_argument("--providers", nargs="*", default=[], choices=("box", "pinecone", "deepgram"),
                        help="V6: only the connectors that a person has connected")
    runner.add_argument("--model-provider", default="openrouter")
    runner.add_argument("--model", help="V7: model name as the provider spells it")
    note = commands.add_parser("note")
    note.add_argument("check", choices=TITLES)
    note.add_argument("verdict", choices=VERDICTS[:3])
    note.add_argument("text")
    commands.add_parser("render")
    args = parser.parse_args()

    if args.action == "plan":
        defaults = argparse.Namespace(
            samples=10, idle_seconds=30, providers=["box", "pinecone", "deepgram"], model_provider="openrouter", model=None
        )
        for check, function in CHECKS.items():
            dry = Runner("fly", "ORG", "icm-main", dry=True, options=defaults)
            function(dry)
            print(f"\n{check}. {TITLES[check]}")
            for step in dry.steps:
                print(f"  {step.what}\n    {step.command}")
        return 0
    if args.action == "run":
        fly = str(Path(args.fly).resolve()) if Path(args.fly).exists() else args.fly
        live = Runner(fly, args.org, args.sprite, dry=False, options=args)
        stopped = None
        try:
            CHECKS[args.check](live)
        except StopCheck as reason:
            stopped = str(reason)
            print(stopped, file=sys.stderr)
        finally:
            save(args.check, live.steps, stopped)
    elif args.action == "note":
        path = SAVED / f"{args.check}.json"
        record = json.loads(path.read_text(encoding="utf-8"))
        record.update(verdict=args.verdict, note=args.text)
        path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8", newline="\n")
    DOCUMENT.write_text(render(), encoding="utf-8", newline="\n")
    print(f"wrote {DOCUMENT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
