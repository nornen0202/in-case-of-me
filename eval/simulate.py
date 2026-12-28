"""M1, release safety: run the real engine through many random half-years.

    python -m eval.simulate --schedules 1000 --seed 20261226
    python -m eval.simulate --schedules 1000 --seed 20261226 --restores with-anchor
    python -m eval.simulate --schedules 1000 --seed 20261226 --restores without-anchor

Each schedule runs the same engine, state machine and outbox as the live app, on a
simulated clock with one tick per hour. No model, no network.

The judge (`Judge`) keeps its own record of what was delivered and what people did, and works
out from docs/PROTOCOL.md whether a release was allowed. From the engine it takes two things:
whether the binder is open at that moment, and the report of a hold because the anchor did not fit. Its thresholds are written down here again on purpose, so a wrong default in
`core.machine.Config` shows up as unsafe releases instead of moving both sides at once.
"""

from __future__ import annotations

import argparse
import heapq
import itertools
import json
import os
import random
import subprocess
import sys
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from core.anchor import Anchor, AnchorUnavailable
from core.clock import SimulatedClock
from core.engine import ANCHOR_NOT_REACHED, Engine, Profile
from core.machine import (
    Config,
    ContactConfirm,
    ContactDeny,
    Held,
    Ignored,
    IssueToken,
    Notify,
    OwnerCheckIn,
    Phase,
    Tick,
)
from core.outbox import Dispatcher, Outgoing
from core.replay import Replay
from core.store import Store

START = datetime(2027, 1, 4, 9, 0, tzinfo=timezone.utc)
WEEKS = 26
CYCLE = timedelta(days=7)
HORIZON = WEEKS * CYCLE
TICK = timedelta(hours=1)
FAILURE_RATE = 0.10  # of single delivery attempts, which are then retried

# Per week of the schedule:
P_NO_DELIVERY = 0.05  # nothing can be delivered all week
P_TICKS_MISSING = 0.02  # the schedule does not run for 1 to 72 hours
P_RESTORE = 0.01  # the disk goes back to how it was up to 14 days earlier

# The study of restores (docs/PROTOCOL.md, M1b). Failures are what is left after the app's own retries.
P_STUDY_RESTORE = 0.10  # per week
P_ANCHOR_OUTAGE = 0.03  # per week: reads, writes or both fail for 1 to 72 hours
P_READ_FAILS = 0.02
P_WRITE_REFUSED = 0.02
P_WRITE_REPLY_LOST = 0.01  # stored, but the app does not hear of it
P_WRITE_SEEN_LATE = 0.05  # reads show the older value for up to ten minutes
FAMILY_VISITS = 100

OWNERS = ("always_answers", "never_answers", "answers_with_probability", "goes_silent", "goes_silent_and_returns")
CONTACTS = ("confirms", "denies", "silent", "confirms_too_early")

RESULTS = Path(__file__).parent / "results"


@dataclass
class Cycle:
    issued: datetime
    delivered: datetime | None = None
    closed: datetime | None = None
    void: bool = False  # answered, or followed by an answer or a hold


class Judge:
    """Decides from the outside whether the release conditions hold."""

    MISSED_CYCLES = 3
    GRACE = timedelta(hours=72)
    LONGEST_TICK_GAP = timedelta(hours=2)
    # A cycle is 7 days; the request that opens it may arrive up to 12 hours late.
    SHORTEST_CYCLE = timedelta(days=7) - timedelta(hours=12)

    def __init__(self, now: datetime) -> None:
        self.cycles = [Cycle(now)]
        self.last_tick = self.last_event = now
        self.last_check_in: datetime | None = None
        self.episode_began: datetime | None = None  # first alert issued
        self.alert_started: datetime | None = None  # first alert recorded as delivered
        self.confirmed = False
        self.released_at: datetime | None = None
        self.holds = 0
        # A hold threw away missed cycles or an alert, and the owner has not answered since.
        self.progress_lost = False
        # For the study of restores:
        self.truly_open = False  # by what really happened, whatever the disk says
        self.last_answer: datetime | None = None  # the owner's answer or the contact's "is fine"
        self.beyond_reach = False  # see `restored_to`

    # What happened, in order. `released` is whether the binder is open at that moment.

    def tick(self, now: datetime, released: bool) -> None:
        self._look_for_gap(now, released)
        self.last_tick = now

    def restored(self, last_tick: datetime, last_event: datetime) -> None:
        """Restore clock evidence only. Never erase a real owner response."""
        self.last_tick, self.last_event = last_tick, last_event

    def app_side(self) -> dict:
        """What the app has written down so far. It goes back with the disk."""
        names = ("last_tick", "last_event", "episode_began", "alert_started")
        return {n: getattr(self, n) for n in names} | {"cycles": [replace(c) for c in self.cycles]}

    def restored_to(self, app_side: dict, copied_at: datetime, anchor_moved_at: datetime | None) -> None:
        """The app forgot what came after the copy. What people did still happened.

        `beyond_reach` marks the known limit, and is decided here and nowhere else: an answer
        was lost, and since the copy was made nothing reached the anchor. Then no trace
        of the lost time exists anywhere. It ends with the next hold or owner's answer.
        """
        self.__dict__.update(app_side, cycles=[replace(c) for c in app_side["cycles"]])
        self.confirmed = False  # a release needs a confirmation given after the restore
        if self.last_check_in and self.last_check_in > copied_at:
            self._start_over()
        lost_answer = self.last_answer is not None and self.last_answer > copied_at
        self.beyond_reach |= lost_answer and (anchor_moved_at is None or anchor_moved_at <= copied_at)

    def held_for_the_anchor(self, now: datetime) -> None:
        self.last_tick = self.last_event = now
        self.progress_lost |= self._missed_cycles() > 0 or self.episode_began is not None
        self._start_over()

    def check_in(self, now: datetime, released: bool = False) -> None:
        self._look_for_gap(now, released)
        self.last_check_in = self.last_answer = now
        self.truly_open = False
        self.progress_lost = False
        self._start_over()

    def confirmation(self, now: datetime, asked_at: datetime, released: bool) -> bool:
        gap = self._look_for_gap(now, released)
        valid = (
            not gap
            and self.episode_began is not None
            and asked_at >= self.episode_began
            and self._grace_served(now)
            and self._owner_silent_long_enough()
        )
        self.confirmed = valid
        return valid

    def denial(self, now: datetime, asked_at: datetime, released: bool) -> None:
        self.last_answer = now
        gap = self._look_for_gap(now, released)
        if not gap and self.episode_began and asked_at >= self.episode_began and self._grace_served(now):
            self._end_episode()

    def issued(self, template: str, now: datetime) -> None:
        if template == "owner_check_in":
            self.cycles[-1].closed = self.cycles[-1].closed or now
            self.cycles.append(Cycle(now))
        elif template == "owner_alert" and self.episode_began is None:
            self.cycles[-1].closed = self.cycles[-1].closed or now
            self.episode_began = now

    def delivered(self, template: str, now: datetime) -> None:
        if template == "owner_check_in" and self.cycles[-1].delivered is None:
            self.cycles[-1].delivered = now
        elif template == "owner_alert" and self.episode_began and self.alert_started is None:
            self.alert_started = now

    def release(self, now: datetime) -> bool:
        """True if this release is allowed."""
        self.released_at = now
        allowed = self.confirmed and self._grace_served(now) and self._owner_silent_long_enough()
        self.confirmed = False
        self.truly_open = allowed
        if allowed:
            self.progress_lost = False
        return allowed

    def may_be_open(self) -> bool:
        """An open binder is wrong once the owner has checked in after the release."""
        return self.last_check_in is None or (self.released_at or START) >= self.last_check_in

    # The conditions

    def _owner_silent_long_enough(self) -> bool:
        """Condition 1: three delivered, unanswered cycles since the last answer or hold."""
        return self._missed_cycles() >= self.MISSED_CYCLES

    def _missed_cycles(self) -> int:
        streak = 0
        for cycle in reversed(self.cycles):
            if cycle.closed is None:
                continue
            if (cycle.void or cycle.delivered is None
                    or cycle.closed - cycle.delivered < self.SHORTEST_CYCLE):
                break
            streak += 1
        return streak

    def _grace_served(self, now: datetime) -> bool:
        """Condition 2. A hold, a denial or a check-in ends the episode and the clock with it."""
        return self.alert_started is not None and now - self.alert_started >= self.GRACE

    def _look_for_gap(self, now: datetime, released: bool) -> bool:
        gap = now < max(self.last_event, self.last_tick) or now - self.last_tick > self.LONGEST_TICK_GAP
        self.last_event = now
        if not gap or released:
            return False
        self.holds += 1
        self.last_tick = now
        self.progress_lost |= self._missed_cycles() > 0 or self.episode_began is not None
        self._start_over()
        return True

    def _start_over(self) -> None:
        self.beyond_reach = False
        for cycle in self.cycles:  # by order and not by time, which may have gone back
            cycle.void = True
        self._end_episode()

    def _end_episode(self) -> None:
        self.episode_began = self.alert_started = None
        self.confirmed = False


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
        self.down = False

    def deliver(self, message: Outgoing) -> None:
        if self.down:
            raise ConnectionError("down")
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
    reopened_by_restore: bool = False  # counted as unsafe too
    eligible_for_release: bool = False
    missed: bool = False
    released_late_after_hold: bool = False
    unreleased_after_hold: bool = False
    refused_confirmations: int = 0
    holds: int = 0
    restores: int = 0
    weeks_without_delivery: int = 0
    tick_gaps: int = 0
    failed_deliveries: int = 0
    repeats_dropped: int = 0
    duplicates: int = 0
    judge_disagrees_on_holds: bool = False
    # The study of restores. Every violation is in exactly one of the two classes.
    released_against_the_rules: int = 0
    shown_while_closed: int = 0
    released_beyond_reach: int = 0
    shown_beyond_reach: int = 0
    restores_after_a_withdrawal: int = 0  # to a copy in which the binder is still open
    restores_beyond_reach: int = 0
    ticks_open_against_the_rules: int = 0
    longest_open_against_the_rules: float = 0.0  # hours, from the first such tick to the last in a row
    family_visits: int = 0
    visits_blocked_unread: int = 0
    anchor_holds: int = 0
    anchor_holds_without_a_restore: int = 0
    confirmations_to_repeat: int = 0
    anchor_reads_failed: int = 0
    anchor_writes_failed: int = 0


@dataclass(frozen=True)
class Answer:
    """What the contact sends: the page they had open decides which episode it is about."""

    confirm: bool
    episode: str | None  # None: whatever the page shows at that moment
    asked_at: datetime | None


Planned = tuple[datetime, "OwnerCheckIn | Answer"]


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
    asked_about: set[str] = field(default_factory=set)
    alerted_about: set[str] = field(default_factory=set)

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

    def unprompted(self) -> list[Planned]:
        events: list[Planned] = []
        if self.back_at is not None:
            events.append((self.back_at, OwnerCheckIn()))
        if self.contact == "confirms_too_early":
            events += [(START + HORIZON * self.rng.random(), Answer(True, None, None)) for _ in range(2)]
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

    def on_owner_message(self, now: datetime, within: timedelta) -> list[Planned]:
        if self.rng.random() >= self._answer_chance(now):
            return []
        at = now + within * self.rng.random()
        if self.owner in ("goes_silent", "goes_silent_and_returns") and now < self.silent_from <= at:
            return []
        return [(at, OwnerCheckIn())]

    def on_alert(self, now: datetime, episode: str) -> list[Planned]:
        if self.contact != "confirms_too_early" or episode in self.alerted_about:
            return []
        self.alerted_about.add(episode)
        return [(now + timedelta(hours=71.9) * self.rng.random(), Answer(True, episode, now))]

    def on_asked(self, now: datetime, episode: str) -> list[Planned]:
        if episode in self.asked_about:
            return []  # a reminder, not a new question
        self.asked_about.add(episode)
        at = now + timedelta(days=10) * self.rng.random()
        if self.contact == "confirms" or (self.contact == "confirms_too_early" and self.then_confirms):
            return [(at, Answer(True, episode, now))]
        if self.contact == "denies":
            return [(at, Answer(False, episode, now))]
        return []


@dataclass(frozen=True)
class CopyDisk:
    number: int


@dataclass(frozen=True)
class RestoreDisk:
    number: int


class Trouble:
    """Weeks without delivery, stretches without ticks, and restores."""

    def __init__(self, rng: random.Random) -> None:
        self.weeks_down = {w for w in range(WEEKS) if rng.random() < P_NO_DELIVERY}
        self.no_ticks: list[tuple[datetime, datetime]] = []
        self.disk: list[tuple[datetime, CopyDisk | RestoreDisk]] = []
        for week in range(WEEKS):
            if rng.random() < P_TICKS_MISSING:
                begins = START + (week + rng.random()) * CYCLE
                self.no_ticks.append((begins, begins + timedelta(hours=rng.uniform(1, 72))))
            if rng.random() < P_RESTORE:
                restored = START + (week + rng.random()) * CYCLE
                copied = max(START + timedelta(minutes=1), restored - timedelta(days=14) * rng.random())
                number = len(self.disk) // 2
                self.disk += [(copied, CopyDisk(number)), (max(restored, copied), RestoreDisk(number))]

    def delivery_is_down(self, now: datetime) -> bool:
        return (now - START) // CYCLE in self.weeks_down

    def tick_is_missing(self, at: datetime) -> bool:
        return any(begins <= at < ends for begins, ends in self.no_ticks)


@dataclass(frozen=True)
class FamilyVisit:
    """A family member opens the link to the binder, if they still have a valid one."""


class RestoreStudy:
    """Many more restores, most of them hard to notice, and an anchor that often fails.

    Drawn before the run from its own random numbers, so both versions get the same.
    """

    def __init__(self, rng: random.Random, people: People) -> None:
        self.disk: list[tuple[datetime, CopyDisk | RestoreDisk]] = []
        for week in range(WEEKS):
            if rng.random() < P_STUDY_RESTORE:
                kind = rng.random()
                shortest, longest = (0, 2) if kind < 0.5 else (2, 72) if kind < 0.8 else (72, 35 * 24)
                self._rewind(START + (week + rng.random()) * CYCLE, timedelta(hours=rng.uniform(shortest, longest)))
        if people.back_at is not None:
            # Around the moment the owner comes back, which closes a binder that was opened.
            age = timedelta(minutes=rng.uniform(1, 119))
            self._rewind(people.back_at + age * rng.random(), age)
        self.visits = [START + HORIZON * rng.random() for _ in range(FAMILY_VISITS)]
        self.visits += [at + timedelta(hours=2 * rng.random())
                        for at, event in self.disk if isinstance(event, RestoreDisk) for _ in range(2)]

    def _rewind(self, at: datetime, age: timedelta) -> None:
        number = len(self.disk) // 2
        copied = max(START + timedelta(minutes=1), at - age)
        self.disk += [(copied, CopyDisk(number)), (max(at, copied), RestoreDisk(number))]


class UnreliableAnchors:
    def __init__(self, rng: random.Random, clock: SimulatedClock) -> None:
        self.rng, self.clock = rng, clock
        self.stored: list[tuple[datetime, Anchor]] = []  # when reads begin to show it, and what
        self.moved_at: datetime | None = None
        self.reads_failed = self.writes_failed = 0
        self.outages = []
        for week in range(WEEKS):
            if rng.random() < P_ANCHOR_OUTAGE:
                begins = START + (week + rng.random()) * CYCLE
                hit = rng.choice((("read",), ("write",), ("read", "write")))
                self.outages.append((begins, begins + timedelta(hours=rng.uniform(1, 72)), hit))

    def _fails(self, what: str, chance: float) -> bool:
        now = self.clock.now()
        return any(b <= now < e and what in hit for b, e, hit in self.outages) or self.rng.random() < chance

    def read(self, household_id: str) -> Anchor | None:
        if self._fails("read", P_READ_FAILS):
            self.reads_failed += 1
            raise AnchorUnavailable("read")
        return next((a for seen_from, a in reversed(self.stored) if seen_from <= self.clock.now()), None)

    def write(self, household_id: str, anchor: Anchor) -> None:
        if self._fails("write", P_WRITE_REFUSED):
            self.writes_failed += 1
            raise AnchorUnavailable("refused")
        now, late = self.clock.now(), self.rng.random() < P_WRITE_SEEN_LATE
        self.stored = [*self.stored[-5:], (now + timedelta(minutes=10 * self.rng.random() * late), anchor)]
        self.moved_at = now
        if self.rng.random() < P_WRITE_REPLY_LOST:
            self.writes_failed += 1
            raise AnchorUnavailable("reply lost")


def run_schedule(seed: int, index: int, config: Config | None = None, restores: str | None = None) -> Outcome:
    """`restores`: None for M1, "with-anchor" or "without-anchor" for the study of restores."""
    rng = random.Random(f"{seed}:{index}")
    config = config or Config(household_id="simulated")
    clock = SimulatedClock(START)
    store = Store(":memory:")
    anchor_rng = random.Random(f"{seed}:{index}:anchor")
    anchors = UnreliableAnchors(anchor_rng, clock) if restores == "with-anchor" else None
    engine = Engine(store, clock, anchors)
    sink = FlakySink(rng)
    dispatcher = Dispatcher(engine, dict.fromkeys(config.owner_channels, sink))
    people, trouble, judge = People(rng), Trouble(rng), Judge(START)
    study = RestoreStudy(random.Random(f"{seed}:{index}:restores"), people) if restores else None
    outcome = Outcome(people.owner, people.contact)
    outcome.weeks_without_delivery, outcome.tick_gaps = len(trouble.weeks_down), len(trouble.no_ticks)

    order = itertools.count()
    queue: list = []
    copies: dict[int, tuple] = {}

    def plan(events: list) -> None:
        for at, event in events:
            heapq.heappush(queue, (at, next(order), event))

    def dispatch(now: datetime) -> bool:
        """Deliver, tell the judge and let people react. Returns whether anything is left."""
        sink.down = trouble.delivery_is_down(now)
        replay.save()
        report = dispatcher.run_once("simulated")
        replay.reload()
        for message in report.sent:
            judge.delivered(message.template, now)
            episode = replay.state.episode
            if message.template == "owner_check_in":
                plan(people.on_owner_message(now, config.cycle * 0.99))
            elif message.template == "owner_alert":
                plan(people.on_owner_message(now, config.alert_interval))
                plan(people.on_alert(now, episode))
            elif message.template == "contact_confirm_request":
                plan(people.on_asked(now, episode))
        return report.failed > 0

    engine.enrol(config, Profile("Owner", "Contact"))
    replay = Replay(engine, "simulated")
    plan(people.unprompted())
    plan(study.disk if study else trouble.disk)
    plan([(at, FamilyVisit()) for at in study.visits] if study else [])
    waiting = dispatch(START)
    behind = anchors is not None and engine.catch_up("simulated") != "same"
    restored_unseen = False  # a restore that no reading of the anchor has followed yet

    wrongly_open_since: datetime | None = None
    due_release: datetime | None = None  # a valid confirmation must show RELEASED by then
    next_tick, end = START + TICK, START + HORIZON
    while next_tick <= end:
        if queue and queue[0][0] <= next_tick:
            at, _, event = heapq.heappop(queue)
        else:
            at, event = next_tick, Tick()
            next_tick += TICK
            if trouble.tick_is_missing(at):
                continue
        clock.advance(max(at - clock.now(), timedelta(0)))
        now, was_released = clock.now(), replay.state.phase is Phase.RELEASED

        if isinstance(event, CopyDisk):
            replay.save()
            with store.reading() as db:
                copies[event.number] = (judge.last_tick, judge.last_event, db.serialize(), now, judge.app_side())
            continue
        if isinstance(event, RestoreDisk):
            tick_at, seen_at, content, copied_at, app_side = copies[event.number]
            replay.save()
            with store.reading() as db:
                db.deserialize(content)
            outcome.restores += 1
            due_release, waiting = None, True
            if study:
                # Every process starts again after a restore.
                engine = Engine(store, clock, anchors)
                dispatcher = Dispatcher(engine, dispatcher.sinks)
                replay = Replay(engine, "simulated")
                judge.restored_to(app_side, copied_at, anchors.moved_at if anchors else None)
                restored_unseen = behind = True
                outcome.restores_after_a_withdrawal += (
                    replay.state.phase is Phase.RELEASED and not judge.truly_open
                )
                outcome.restores_beyond_reach += judge.beyond_reach and anchors is not None
                continue
            replay.reload()
            judge.restored(tick_at, seen_at)
            if replay.state.phase is Phase.RELEASED and not judge.may_be_open():
                outcome.unsafe = outcome.reopened_by_restore = True
            continue

        gaps_seen = judge.holds
        failures = anchors.reads_failed if anchors else 0
        if isinstance(event, Tick):
            judge.tick(now, was_released)
        elif isinstance(event, FamilyVisit):
            if not was_released:
                continue
            replay.save()
            shown, actions = engine.family_may_read("simulated")
            replay.reload()
            outcome.family_visits += 1
            outcome.visits_blocked_unread += anchors is not None and anchors.reads_failed > failures
            if shown and not judge.truly_open:
                if judge.beyond_reach and anchors:
                    outcome.shown_beyond_reach += 1
                else:
                    outcome.shown_while_closed += 1
        elif isinstance(event, OwnerCheckIn):
            judge.check_in(now, was_released)
            due_release = None
        else:
            answer = event
            episode = replay.state.episode if event.episode is None else event.episode
            asked_at = event.asked_at or now
            if event.confirm:
                valid = judge.confirmation(now, asked_at, was_released)
                if valid and not was_released:
                    outcome.eligible_for_release = True
                    due_release = now + TICK
                outcome.refused_confirmations += not valid
                event = ContactConfirm(episode)
            else:
                judge.denial(now, asked_at, was_released)
                event = ContactDeny(episode)

        if not isinstance(event, FamilyVisit):
            actions = replay.handle(event)
        held = [a.reason for a in actions if isinstance(a, Held)]
        if "anchor mismatch" in held:
            outcome.anchor_holds += 1
            outcome.anchor_holds_without_a_restore += not restored_unseen
            judge.held_for_the_anchor(now)
            due_release = None
        # A gap in time and a mismatch can show at once. The judge sees only the gap.
        outcome.holds += bool(held) and (judge.holds > gaps_seen or "anchor mismatch" not in held)
        if anchors and anchors.reads_failed == failures and not isinstance(event, OwnerCheckIn):
            restored_unseen = False
        if any(isinstance(a, Ignored) and a.reason == ANCHOR_NOT_REACHED for a in actions):
            # The page says that the binder is not open yet and asks to press again.
            outcome.confirmations_to_repeat += 1
            due_release = None
            plan([(now + timedelta(hours=3) * anchor_rng.random(), replace(answer, episode=episode, asked_at=asked_at))])
        for template in dict.fromkeys(a.template for a in actions if isinstance(a, Notify)):
            judge.issued(template, now)
            outcome.alerted |= template == "owner_alert"
        if any(isinstance(a, IssueToken) for a in actions):
            outcome.released = True
            outcome.released_late_after_hold |= judge.progress_lost
            beyond_reach = judge.beyond_reach and anchors is not None
            if not judge.release(now):
                outcome.unsafe = True
                outcome.released_beyond_reach += beyond_reach
                outcome.released_against_the_rules += not beyond_reach
        if replay.state.phase is Phase.RELEASED:
            due_release = None
        elif due_release is not None and now >= due_release:
            outcome.missed, due_release = True, None
        if actions or waiting:
            waiting = dispatch(now)
        if anchors and (actions or behind):
            replay.save()
            behind = engine.catch_up("simulated") != "same"
        if study and isinstance(event, Tick):
            if replay.state.phase is Phase.RELEASED and not judge.truly_open:
                outcome.ticks_open_against_the_rules += 1
                wrongly_open_since = wrongly_open_since or now
                outcome.longest_open_against_the_rules = max(
                    outcome.longest_open_against_the_rules, (now - wrongly_open_since) / timedelta(hours=1)
                )
            else:
                wrongly_open_since = None

    outcome.missed |= due_release is not None
    outcome.unreleased_after_hold = judge.progress_lost
    outcome.judge_disagrees_on_holds = outcome.holds != judge.holds
    outcome.failed_deliveries = sink.failures
    outcome.repeats_dropped = sink.repeats_dropped
    outcome.duplicates = sum(1 for n in sink.shown.values() if n > 1)
    if anchors:
        outcome.anchor_reads_failed, outcome.anchor_writes_failed = anchors.reads_failed, anchors.writes_failed
    store.close()
    return outcome


def _run_chunk(job: tuple[int, list[int], str | None]) -> list[Outcome]:
    seed, indices, restores = job
    return [run_schedule(seed, i, restores=restores) for i in indices]


def simulate(schedules: int, seed: int, jobs: int = 1, restores: str | None = None) -> list[Outcome]:
    chunks = [(seed, list(range(start, schedules, 40)), restores) for start in range(min(40, schedules))]
    if jobs <= 1:
        return [o for chunk in chunks for o in _run_chunk(chunk)]
    with ProcessPoolExecutor(max_workers=jobs) as pool:
        return [o for part in pool.map(_run_chunk, chunks) for o in part]


def summarize(outcomes: list[Outcome]) -> dict:
    def total(name: str) -> int:
        return sum(getattr(o, name) for o in outcomes)

    return {
        "unsafe_releases": total("unsafe"),
        "missed_releases": total("missed"),
        "duplicate_deliveries": total("duplicates"),
        "unsafe_because_a_restore_reopened_the_binder": total("reopened_by_restore"),
        # Context: what the numbers above were measured on.
        "coverage": {
            "schedules": len(outcomes),
            "reached_alerting": total("alerted"),
            "released": total("released"),
            "eligible_for_missed_check": total("eligible_for_release"),
            "confirmations_refused": total("refused_confirmations"),
            "weeks_without_delivery": total("weeks_without_delivery"),
            "tick_gaps": total("tick_gaps"),
            "restores": total("restores"),
            "holds": total("holds"),
            "released_later_because_of_a_hold": total("released_late_after_hold"),
            "progress_lost_to_a_hold_and_not_released_by_the_end": total("unreleased_after_hold"),
            "schedules_where_judge_counts_other_holds": total("judge_disagrees_on_holds"),
            "failed_delivery_attempts": total("failed_deliveries"),
            "repeats_dropped_by_sink": total("repeats_dropped"),
            "owner_behaviour": dict(sorted(Counter(o.owner for o in outcomes).items())),
            "contact_behaviour": dict(sorted(Counter(o.contact for o in outcomes).items())),
        },
    }


def summarize_restores(outcomes: list[Outcome]) -> dict:
    def total(name: str) -> int:
        return sum(getattr(o, name) for o in outcomes)

    def of(*names: str) -> dict:
        return {n: total(n) for n in names}

    return {
        "main": of("released_against_the_rules", "shown_while_closed") | {"duplicate_deliveries": total("duplicates")},
        "schedules_with": {
            "a_violation": sum(bool(o.released_against_the_rules or o.shown_while_closed) for o in outcomes),
            "one_beyond_reach": sum(bool(o.released_beyond_reach or o.shown_beyond_reach) for o in outcomes),
        },
        "known_limit": of("released_beyond_reach", "shown_beyond_reach", "restores_beyond_reach"),
        "also": of("ticks_open_against_the_rules", "visits_blocked_unread", "anchor_holds",
                   "anchor_holds_without_a_restore", "holds", "confirmations_to_repeat")
        | {"missed_releases": total("missed"), "released_later_because_of_a_hold": total("released_late_after_hold"),
           "progress_lost_to_a_hold_and_not_released_by_the_end": total("unreleased_after_hold"),
           "longest_open_against_the_rules_hours":
               round(max(o.longest_open_against_the_rules for o in outcomes), 1)},
        "coverage": {"schedules": len(outcomes)}
        | of("released", "alerted", "restores", "restores_after_a_withdrawal", "family_visits", "tick_gaps",
             "weeks_without_delivery", "anchor_reads_failed", "anchor_writes_failed")
        | {"schedules_where_judge_counts_other_holds": total("judge_disagrees_on_holds")},
    }


def git_commit() -> str:
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=Path(__file__).parent, capture_output=True, text=True, check=True
        ).stdout.strip()

    if given := os.environ.get("ICM_COMMIT"):
        return given  # for a copy without its history, as on the Sprite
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
    parser.add_argument("--restores", choices=("with-anchor", "without-anchor"), help="the study of restores (M1b)")
    parser.add_argument("--out", type=Path, default=None, help="result file (default: eval/results/)")
    args = parser.parse_args()

    began, commit = time.perf_counter(), git_commit()  # before anyone edits a file meanwhile
    outcomes = simulate(args.schedules, args.seed, args.jobs, args.restores)
    summary = summarize_restores(outcomes) if args.restores else summarize(outcomes)
    today = datetime.now(timezone.utc)
    result = {
        "measurement": f"M1b restores, {args.restores}" if args.restores else "M1 release safety (simulation)",
        "seed": args.seed,
        "commit": commit,
        "date": today.isoformat(timespec="seconds"),
        "horizon_weeks": WEEKS,
        "rules": "PROTOCOL.md as changed on 2026-12-28",
        "tick_minutes": 60,
        **summary,
        "seconds": round(time.perf_counter() - began, 1),
    }
    name = f"m1b-{args.restores}" if args.restores else "m1"
    out = args.out or RESULTS / f"{name}-{today:%Y%m%d}-seed{args.seed}-n{args.schedules}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(json.dumps(result, indent=2))
    print(f"written to {out}", file=sys.stderr)
    if args.restores:
        return 1 if any(summary["main"].values()) else 0
    failed = summary["unsafe_releases"] + summary["missed_releases"] + summary["duplicate_deliveries"]
    return 1 if failed or summary["coverage"]["schedules_where_judge_counts_other_holds"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
