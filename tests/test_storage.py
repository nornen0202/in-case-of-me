"""Ledger, engine and outbox, including a process that dies at every awkward moment."""

import sqlite3
import subprocess
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from core import ledger
from core.clock import SimulatedClock
from core.engine import Engine, Profile, UnknownHousehold
from core.machine import Config, ContactConfirm, OwnerCheckIn, Phase, Tick
from core.outbox import Dispatcher
from core.store import Store

T0 = datetime(2027, 1, 4, 9, tzinfo=timezone.utc)
CONFIG = Config(household_id="h", family_ids=("maya", "sam"))
ROOT = Path(__file__).parent.parent


class SimulatedCrash(BaseException):
    """Not an Exception, so nothing in the outbox can swallow it."""


class Service:
    """An outside service. It lives on when our process dies."""

    def __init__(self, accepts_idempotency_key: bool) -> None:
        self.accepts_idempotency_key = accepts_idempotency_key
        self.shown: Counter[str] = Counter()
        self.down = False

    def deliver(self, message) -> None:
        if self.down:
            raise ConnectionError("down")
        if self.accepts_idempotency_key and self.shown[message.key]:
            return
        self.shown[message.key] += 1


class World:
    def __init__(self, path) -> None:
        self.path = path
        self.clock = SimulatedClock(T0)
        self.open()
        self.engine.enrol(CONFIG, Profile("Evelyn", "Ruth"))

    def open(self) -> None:
        self.store = Store(self.path)
        self.engine = Engine(self.store, self.clock)

    def reopen(self) -> None:
        self.store.close()
        self.open()

    def tick_after(self, **delta):
        self.clock.advance(timedelta(**delta))
        return self.engine.handle("h", Tick())

    def dispatcher(self, service, crash_hook=None):
        channels = ("push", "email", "checkpoint")
        return Dispatcher(self.store, self.clock, dict.fromkeys(channels, service), crash_hook=crash_hook)

    def release(self):
        for _ in range(3):
            self.tick_after(days=7)
        self.tick_after(days=3)
        state, _ = self.engine.handle("h", ContactConfirm())
        assert state.phase is Phase.RELEASED

    def statuses(self) -> dict[str, str]:
        with self.store.reading() as db:
            return dict(db.execute("SELECT key, status FROM outbox"))


@pytest.fixture
def world(tmp_path):
    world = World(tmp_path / "icm.sqlite")
    yield world
    world.store.close()


# --- Ledger ---


def test_ledger_verifies_and_survives_a_restart(world):
    world.release()
    world.reopen()
    with world.store.reading() as db:
        result = ledger.verify(db, "h")
    assert result.ok and result.entries == 6


@pytest.mark.parametrize(
    "tamper",
    [
        "UPDATE ledger SET data = replace(data, 'ALERTING', 'ACTIVE') WHERE seq = 4",
        "UPDATE ledger SET at = '2027-01-01T00:00:00+00:00' WHERE seq = 4",
        "DELETE FROM ledger WHERE seq = 4",
        "UPDATE ledger SET hash = prev_hash WHERE seq = 4",
    ],
)
def test_ledger_shows_where_it_was_changed(world, tamper):
    world.release()
    with world.store.reading() as db:
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            db.execute(tamper)
        db.execute("DROP TRIGGER ledger_no_update")
        db.execute("DROP TRIGGER ledger_no_delete")
        db.execute(tamper)
        result = ledger.verify(db, "h")
    assert not result.ok and result.broken_at in (4, 5)


def test_ledger_records_an_ignored_confirmation(world):
    world.engine.handle("h", ContactConfirm())
    with world.store.reading() as db:
        last = ledger.entries(db, "h")[-1]
    assert last.kind == "ContactConfirm" and last.data["actions"][0]["type"] == "Ignored"


# --- Engine ---


def test_state_and_config_survive_a_restart(world):
    world.release()
    before = world.engine.load("h")
    world.reopen()
    assert world.engine.load("h") == before
    assert before[0] == CONFIG


def test_an_event_is_saved_whole_or_not_at_all(world, monkeypatch):
    for _ in range(2):
        world.tick_after(days=7)
    before, waiting = world.engine.load("h"), world.statuses()

    def crash(*args):
        raise SimulatedCrash

    monkeypatch.setattr("core.engine.ledger.append", crash)
    with pytest.raises(SimulatedCrash):
        world.tick_after(days=7)
    monkeypatch.undo()
    world.reopen()
    assert world.engine.load("h") == before and world.statuses() == waiting
    assert world.engine.handle("h", Tick())[0].phase is Phase.ALERTING


def test_family_tokens_exist_only_while_released(world):
    assert world.engine.active_token("h", "maya") is None
    world.release()
    token = world.engine.active_token("h", "maya")
    assert world.engine.find_token(token).recipient == "maya"
    assert token != world.engine.active_token("h", "sam") and len(token) >= 40
    world.engine.handle("h", OwnerCheckIn())
    assert world.engine.find_token(token) is None
    assert world.engine.active_token("h", "owner") is not None


def test_unknown_household(world):
    with pytest.raises(UnknownHousehold):
        world.engine.handle("nobody", Tick())


# --- Outbox ---


@pytest.mark.parametrize("nth", range(5))
@pytest.mark.parametrize("point", ["before_delivery", "after_delivery", "after_record"])
@pytest.mark.parametrize("accepts_key", [True, False])
def test_a_crash_at_any_point_loses_nothing(world, point, nth, accepts_key):
    """Five messages wait after a release: two alerts' worth of family mail and more."""
    world.release()
    expected = {k for k, status in world.statuses().items() if status == "PENDING"}
    assert len(expected) > nth
    service, calls = Service(accepts_key), Counter()

    def crash_hook(reached, key):
        calls[reached] += 1
        if reached == point and calls[reached] == nth + 1:
            raise SimulatedCrash

    with pytest.raises(SimulatedCrash):
        world.dispatcher(service, crash_hook).run_once("h")
    world.reopen()
    world.dispatcher(service).run_once("h")

    assert set(service.shown) == expected
    assert {k for k, status in world.statuses().items() if status == "PENDING"} == set()
    repeated = [k for k, n in service.shown.items() if n > 1]
    if accepts_key or point != "after_delivery":
        assert repeated == []  # exactly once
    else:
        assert len(repeated) == 1  # at least once: the message in flight came twice


def test_a_failed_delivery_waits_for_the_next_run(world):
    service = Service(True)
    service.down = True
    assert world.dispatcher(service).run_once("h").failed == 1
    service.down = False
    assert world.dispatcher(service).run_once("h").sent == 1
    assert world.dispatcher(service).run_once("h").sent == 0


def test_a_channel_without_a_sink_is_not_reported_as_sent(world):
    report = Dispatcher(world.store, world.clock, {}).run_once("h")
    assert (report.sent, report.failed) == (0, 1)
    assert set(world.statuses().values()) == {"PENDING"}


def test_an_unsent_release_message_is_withdrawn_when_the_owner_returns(world):
    world.release()
    world.engine.handle("h", OwnerCheckIn())
    service = Service(True)
    world.dispatcher(service).run_once("h")
    assert not [k for k in service.shown if ":release:" in k]
    assert [k for k in service.shown if ":false-alarm:" in k]


def test_old_unsent_alerts_are_replaced_not_piled_up(world):
    for _ in range(3):
        world.tick_after(days=7)
    for _ in range(4):
        world.tick_after(hours=12)
    pending = [k for k, s in world.statuses().items() if s == "PENDING" and ":alert-" in k]
    assert len(pending) == 2  # the newest one, on each of two channels


KILLED = """
import os, sys
from datetime import datetime, timezone
from core.clock import SimulatedClock
from core.outbox import Dispatcher
from core.store import Store

class Append:
    accepts_idempotency_key = False
    def deliver(self, message):
        with open(sys.argv[2], "a") as f:
            f.write(message.key + "\\n")

store = Store(sys.argv[1])
hook = lambda point, key: os._exit(9) if point == sys.argv[3] else None
clock = SimulatedClock(datetime(2027, 2, 1, tzinfo=timezone.utc))
Dispatcher(store, clock, dict.fromkeys(("push", "email", "checkpoint"), Append()), crash_hook=hook).run_once("h")
"""


def test_a_real_process_kill_leaves_no_lock_behind(world, tmp_path):
    world.store.close()
    log = tmp_path / "delivered.txt"

    def run(point):
        command = [sys.executable, "-c", KILLED, str(world.path), str(log), point]
        return subprocess.run(command, cwd=ROOT, timeout=60).returncode

    assert run("after_delivery") == 9
    assert run("never") == 0
    keys = log.read_text().split()
    assert len(keys) == 2 and len(set(keys)) == 1  # delivered, killed, delivered again
    world.open()
    assert set(world.statuses().values()) == {"SENT"}
