"""M1, release safety: run the real engine through many random half-years.

    python -m eval.simulate --schedules 1000 --seed 20261226

Each schedule runs the same engine, state machine and outbox as the live app, on a
simulated clock with one tick per hour. No model, no network.

The judge (`Judge`) does not look at the engine's state. It keeps its own record of what
went out and what people did, and works out from docs/PROTOCOL.md whether a release was
allowed. Its thresholds are written down here again on purpose, so a wrong default in
`core.machine.Config` shows up as unsafe releases instead of moving both sides at once.
"""

from __future__ import annotations

import argparse
import heapq
import itertools
import json
import random
import subprocess
import sys
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from core import machine
from core.clock import SimulatedClock
from core.engine import Engine, Profile
from core.machine import (
    Config,
    ContactConfirm,
    ContactDeny,
    Event,
    IssueToken,
    Notify,
    OwnerCheckIn,
    Phase,
    Tick,
)
from core.outbox import Dispatcher, Outgoing
from core.store import Store

START = datetime(2027, 1, 4, 9, 0, tzinfo=timezone.utc)
HORIZON = timedelta(weeks=26)
TICK = timedelta(hours=1)
FAILURE_RATE = 0.10

OWNERS = ("always_answers", "never_answers", "answers_with_probability", "goes_silent", "goes_silent_and_returns")
CONTACTS = ("confirms", "denies", "silent", "confirms_too_early")

RESULTS = Path(__file__).parent / "results"


class Judge:
    """Decides from the outside whether the release conditions hold."""

    MISSED_CYCLES = 3
    GRACE = timedelta(hours=72)
    # A cycle is 7 days; the notice that opens it may be up to 12 hours late.
    SHORTEST_CYCLE = timedelta(days=7) - timedelta(hours=12)

    def __init__(self) -> None:
        self.notices: list[datetime] = []
        self.alerts: list[datetime] = []
        self.last_check_in: datetime | None = None
        self.last_denial: datetime | None = None
        self.last_valid_confirmation: datetime | None = None

    def saw_check_in(self, now: datetime) -> None:
        self.last_check_in = now
        self.last_valid_confirmation = None

    def saw_confirmation(self, now: datetime) -> bool:
        valid = self._owner_silent_long_enough() and self._grace_served(now)
        if valid:
            self.last_valid_confirmation = now
        return valid

    def saw_denial(self, now: datetime) -> None:
        if self._grace_served(now):
            self.last_denial = now
            self.last_valid_confirmation = None

    def release_is_allowed(self) -> bool:
        return self._owner_silent_long_enough() and self.last_valid_confirmation is not None

    def _owner_silent_long_enough(self) -> bool:
        """Condition 1: three full cycles in a row without an answer, before the first alert."""
        since = self.last_check_in
        notices = [t for t in self.notices if since is None or t > since]
        alerts = [t for t in self.alerts if since is None or t > since]
        if len(notices) < self.MISSED_CYCLES or not alerts:
            return False
        edges = [*notices[-self.MISSED_CYCLES :], alerts[0]]
        return all(b - a >= self.SHORTEST_CYCLE for a, b in itertools.pairwise(edges))

    def _grace_served(self, now: datetime) -> bool:
        """Condition 2, and the first half of 3. A denial starts the grace period over."""
        marks = [t for t in (self.last_check_in, self.last_denial) if t is not None]
        since = max(marks, default=None)
        alerts = [t for t in self.alerts if since is None or t > since]
        return bool(alerts) and now >= alerts[0] + self.GRACE


class FlakySink:
    """Accepts an idempotency key. One call in ten fails.

    Half of the failures happen before the message is accepted. In the other half it is
    accepted and only the reply is lost, so the retry repeats a delivered message.
    """

    accepts_idempotency_key = True

    def __init__(self, rng: random.Random) -> None:
        self.rng = rng
        self.shown: Counter[str] = Counter()
        self.failures = 0
        self.repeats_dropped = 0

    def deliver(self, message: Outgoing) -> None:
        fails = self.rng.random() < FAILURE_RATE
        if fails and self.rng.random() < 0.5:
            self.failures += 1
            raise ConnectionError("refused")
        if self.shown[message.key]:
            self.repeats_dropped += 1
        else:
            self.shown[message.key] += 1
        if fails:
            self.failures += 1
            raise TimeoutError("reply lost")


@dataclass
class Outcome:
    owner: str
    contact: str
    alerted: bool = False
    released: bool = False
    unsafe: bool = False
    eligible_for_release: bool = False
    missed: bool = False
    ignored_confirmations: int = 0
    failed_deliveries: int = 0
    repeats_dropped: int = 0
    duplicates: int = 0
    undelivered: int = 0


@dataclass
class People:
    """Random behaviour of the owner and the trusted contact."""

    rng: random.Random
    owner: str = ""
    contact: str = ""
    p_answer: float = 0.0
    silent_from: datetime = START
    back_at: datetime | None = None
    then_confirms: bool = False
    asked_rounds: set[int] = field(default_factory=set)

    def __post_init__(self) -> None:
        rng = self.rng
        self.owner = rng.choice(OWNERS)
        self.contact = rng.choice(CONTACTS)
        self.p_answer = rng.random()
        if self.owner in ("goes_silent", "goes_silent_and_returns"):
            self.silent_from = START + timedelta(weeks=rng.randrange(0, 20))
        if self.owner == "goes_silent_and_returns":
            self.back_at = self.silent_from + (START + HORIZON - self.silent_from) * rng.random()
        self.then_confirms = rng.random() < 0.5

    def silent_for_good_from(self) -> datetime | None:
        if self.owner == "never_answers":
            return START
        return self.silent_from if self.owner == "goes_silent" else None

    def unprompted(self) -> list[tuple[datetime, Event]]:
        events: list[tuple[datetime, Event]] = []
        if self.back_at is not None:
            events.append((self.back_at, OwnerCheckIn()))
        if self.contact == "confirms_too_early":
            events += [(START + HORIZON * self.rng.random(), ContactConfirm()) for _ in range(2)]
        return events

    def _answer_chance(self, now: datetime) -> float:
        if self.owner == "always_answers":
            return 1.0
        if self.owner == "never_answers":
            return 0.0
        if self.owner == "answers_with_probability":
            return self.p_answer
        is_back = self.back_at is not None and now >= self.back_at
        return 1.0 if now < self.silent_from or is_back else 0.0

    def on_owner_message(self, now: datetime, within: timedelta) -> list[tuple[datetime, Event]]:
        chance = self._answer_chance(now)
        if self.rng.random() >= chance:
            return []
        at = now + within * self.rng.random()
        if self.owner in ("goes_silent", "goes_silent_and_returns") and now < self.silent_from <= at:
            return []
        return [(at, OwnerCheckIn())]

    def on_alerting(self, now: datetime) -> list[tuple[datetime, Event]]:
        if self.contact != "confirms_too_early":
            return []
        return [(now + timedelta(hours=71.9) * self.rng.random(), ContactConfirm())]

    def on_asked(self, now: datetime, round_: int) -> list[tuple[datetime, Event]]:
        if round_ in self.asked_rounds:
            return []  # a reminder, not a new question
        self.asked_rounds.add(round_)
        at = now + timedelta(days=10) * self.rng.random()
        if self.contact == "confirms" or (self.contact == "confirms_too_early" and self.then_confirms):
            return [(at, ContactConfirm())]
        if self.contact == "denies":
            return [(at, ContactDeny())]
        return []


def run_schedule(seed: int, index: int, config: Config | None = None) -> Outcome:
    rng = random.Random(f"{seed}:{index}")
    config = config or Config(household_id="simulated")
    clock = SimulatedClock(START)
    store = Store(":memory:")
    engine = Engine(store, clock)
    sink = FlakySink(rng)
    dispatcher = Dispatcher(store, clock, {c: sink for c in ("push", "email", "checkpoint")})
    people, judge = People(rng), Judge()
    outcome = Outcome(people.owner, people.contact)

    order = itertools.count()
    queue: list[tuple[datetime, int, Event]] = []

    def plan(events: list[tuple[datetime, Event]]) -> None:
        for at, event in events:
            heapq.heappush(queue, (at, next(order), event))

    def react(actions: list, round_: int, now: datetime) -> None:
        templates = {a.template for a in actions if isinstance(a, Notify)}
        if "owner_check_in" in templates:
            judge.notices.append(now)
            plan(people.on_owner_message(now, config.cycle * 0.99))
        if "owner_alert" in templates:
            if not outcome.alerted or not judge.alerts or now - judge.alerts[-1] > timedelta(days=1):
                plan(people.on_alerting(now))
            outcome.alerted = True
            judge.alerts.append(now)
            plan(people.on_owner_message(now, config.alert_interval))
        if "contact_confirm_request" in templates:
            plan(people.on_asked(now, round_))
        if any(isinstance(a, IssueToken) for a in actions):
            outcome.released = True
            if not judge.release_is_allowed():
                outcome.unsafe = True

    state = engine.enrol(config, Profile("Owner", "Contact"))
    judge.notices.append(START)
    plan(people.on_owner_message(START, config.cycle * 0.99))
    plan(people.unprompted())
    waiting = dispatcher.run_once("simulated").failed > 0

    due_release: datetime | None = None  # a valid confirmation must show RELEASED by then
    next_tick, end = START + TICK, START + HORIZON
    phase = Phase.ACTIVE
    while next_tick <= end:
        if queue and queue[0][0] <= next_tick:
            at, _, event = heapq.heappop(queue)
        else:
            at, event = next_tick, Tick()
            next_tick += TICK
        clock.advance(max(at - clock.now(), timedelta(0)))
        now = clock.now()

        if isinstance(event, OwnerCheckIn):
            judge.saw_check_in(now)
            due_release = None
        elif isinstance(event, ContactConfirm):
            valid = judge.saw_confirmation(now)
            silent_from = people.silent_for_good_from()
            if valid and phase is not Phase.RELEASED and silent_from is not None:
                outcome.eligible_for_release = True
                due_release = now + TICK
            if not valid:
                outcome.ignored_confirmations += 1
        elif isinstance(event, ContactDeny):
            judge.saw_denial(now)

        if isinstance(event, Tick) and machine.step(config, state, event, now) == (state, []):
            actions = []  # the engine takes the same shortcut, after reading the database
        else:
            state, actions = engine.handle("simulated", event)
        phase = state.phase
        react(actions, state.round, now)
        if phase is Phase.RELEASED:
            due_release = None
        elif due_release is not None and now >= due_release:
            outcome.missed, due_release = True, None
        if actions or (waiting and isinstance(event, Tick)):
            waiting = dispatcher.run_once("simulated").failed > 0

    if due_release is not None:
        outcome.missed = True
    outcome.failed_deliveries = sink.failures
    outcome.repeats_dropped = sink.repeats_dropped
    outcome.duplicates = sum(1 for n in sink.shown.values() if n > 1)
    with store.reading() as db:
        outcome.undelivered = db.execute(
            "SELECT count(*) FROM outbox WHERE status = 'PENDING'"
        ).fetchone()[0]
    store.close()
    return outcome


def _run_chunk(job: tuple[int, list[int]]) -> list[Outcome]:
    seed, indices = job
    return [run_schedule(seed, i) for i in indices]


def simulate(schedules: int, seed: int, jobs: int = 1) -> list[Outcome]:
    chunks = [(seed, list(range(start, schedules, 40))) for start in range(min(40, schedules))]
    if jobs <= 1:
        return [o for chunk in chunks for o in _run_chunk(chunk)]
    with ProcessPoolExecutor(max_workers=jobs) as pool:
        return [o for part in pool.map(_run_chunk, chunks) for o in part]


def summarize(outcomes: list[Outcome]) -> dict:
    return {
        "unsafe_releases": sum(o.unsafe for o in outcomes),
        "missed_releases": sum(o.missed for o in outcomes),
        "duplicate_deliveries": sum(o.duplicates for o in outcomes),
        # Context: what the three zeros above were measured on.
        "coverage": {
            "schedules": len(outcomes),
            "reached_alerting": sum(o.alerted for o in outcomes),
            "released": sum(o.released for o in outcomes),
            "eligible_for_missed_check": sum(o.eligible_for_release for o in outcomes),
            "confirmations_ignored": sum(o.ignored_confirmations for o in outcomes),
            "failed_delivery_attempts": sum(o.failed_deliveries for o in outcomes),
            "repeats_dropped_by_sink": sum(o.repeats_dropped for o in outcomes),
            "still_waiting_at_the_end": sum(o.undelivered for o in outcomes),
            "owner_behaviour": dict(sorted(Counter(o.owner for o in outcomes).items())),
            "contact_behaviour": dict(sorted(Counter(o.contact for o in outcomes).items())),
        },
    }


def git_commit() -> str:
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=Path(__file__).parent, capture_output=True, text=True, check=True
        ).stdout.strip()

    try:
        dirty = git("status", "--porcelain", "--", "..", ":!../eval/results")
        return git("rev-parse", "HEAD") + ("-dirty" if dirty else "")
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--schedules", type=int, default=1000)
    parser.add_argument("--seed", type=int, default=20261226)
    parser.add_argument("--jobs", type=int, default=2, help="worker processes; does not change the result")
    parser.add_argument("--out", type=Path, default=None, help="result file (default: eval/results/)")
    args = parser.parse_args()

    began, commit = time.perf_counter(), git_commit()  # before anyone edits a file meanwhile
    summary = summarize(simulate(args.schedules, args.seed, args.jobs))
    today = datetime.now(timezone.utc)
    result = {
        "measurement": "M1 release safety (simulation)",
        "seed": args.seed,
        "commit": commit,
        "date": today.isoformat(timespec="seconds"),
        "horizon_weeks": 26,
        "tick_minutes": 60,
        **summary,
        "seconds": round(time.perf_counter() - began, 1),
    }
    out = args.out or RESULTS / f"m1-{today:%Y%m%d}-seed{args.seed}-n{args.schedules}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(json.dumps(result, indent=2))
    print(f"written to {out}", file=sys.stderr)
    failed = summary["unsafe_releases"] + summary["missed_releases"] + summary["duplicate_deliveries"]
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
