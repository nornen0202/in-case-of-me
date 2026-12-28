"""Ledger, engine and outbox, including a process that dies at every awkward moment."""

import sqlite3
import subprocess
import sys
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from core import ledger
from core.clock import SimulatedClock
from core.engine import Engine, Profile, UnknownHousehold
from core.machine import Config, ContactConfirm, OwnerCheckIn, Phase, Tick
from core.outbox import Dispatcher, Inbox
from core.replay import Replay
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
        self.open(create=True)
        self.engine.enrol(CONFIG, Profile("Evelyn", "Ruth"))

    def open(self, *, create=False) -> None:
        self.store = Store(self.path, create=create)
        self.engine = Engine(self.store, self.clock)

    def reopen(self) -> None:
        self.store.close()
        self.open()

    def pass_time(self, *, deliver: bool = True, **delta):
        """Hourly ticks, as the schedule sends them."""
        inbox = self.dispatcher(Inbox(self.engine))
        def dispatch():
            if deliver:
                inbox.run_once("h")
        dispatch()
        replay = Replay(self.engine, "h")
        replay.tick_until(self.clock.now() + timedelta(**delta), dispatch)
        return replay.state

    def confirm(self):
        return ContactConfirm(self.engine.load("h")[1].episode)

    def dispatcher(self, service, crash_hook=None):
        return Dispatcher(self.engine, dict.fromkeys(["inbox"], service), crash_hook=crash_hook)

    def release(self):
        self.pass_time(days=24)
        state, _ = self.engine.handle("h", self.confirm())
        assert state.phase is Phase.RELEASED

    def statuses(self) -> dict[str, str]:
        with self.store.reading() as db:
            return dict(db.execute("SELECT key, status FROM outbox"))


@pytest.fixture
def world(tmp_path):
    world = World(tmp_path / "icm.sqlite")
    yield world
    world.store.close()


def test_a_save_that_fails_at_its_last_step_does_not_block_the_next_one(world):
    """While another process reads, everything up to COMMIT works, and COMMIT itself does not."""
    with world.store.reading() as db:
        db.execute("PRAGMA busy_timeout = 10")
    with world.store.reading() as db:
        rows = len(ledger.entries(db, "h"))
    with closing(sqlite3.connect(world.path, isolation_level=None)) as other:
        other.execute("BEGIN")
        other.execute("SELECT * FROM households").fetchall()
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            world.engine.handle("h", OwnerCheckIn(), request_id="request-1")
        other.execute("ROLLBACK")
    world.engine.handle("h", OwnerCheckIn(), request_id="request-2")
    with world.store.reading() as db:  # and nothing of the first one stayed
        assert [r for (r,) in db.execute("SELECT request_id FROM requests")] == ["request-2"]
        assert ledger.verify(db, "h").ok and len(ledger.entries(db, "h")) == rows + 1


# --- Ledger ---


def test_ledger_verifies_and_survives_a_restart(world):
    world.release()
    world.reopen()
    with world.store.reading() as db:
        result = ledger.verify(db, "h")
    assert result.ok and result.entries > 10


@pytest.mark.parametrize(
    "tamper",
    [
        "UPDATE ledger SET data = data || ' ' WHERE seq = 4",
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
    world.engine.handle("h", ContactConfirm("x"))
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
    world.pass_time(days=20, hours=23)
    world.clock.advance(timedelta(hours=1))
    before, waiting = world.engine.load("h"), world.statuses()

    def crash(*args):
        raise SimulatedCrash

    monkeypatch.setattr("core.engine.ledger.append", crash)
    with pytest.raises(SimulatedCrash):
        world.engine.handle("h", Tick())
    monkeypatch.undo()
    world.reopen()
    assert world.engine.load("h") == before and world.statuses() == waiting
    assert world.engine.handle("h", Tick())[0].phase is Phase.ALERTING


def test_family_tokens_exist_only_while_released(world):
    assert world.engine.active_token("h", "maya", "family") is None
    world.release()
    token = world.engine.active_token("h", "maya", "family")
    assert world.engine.find_token(token).recipient == "maya"
    assert token != world.engine.active_token("h", "sam", "family") and len(token) >= 40
    world.engine.handle("h", OwnerCheckIn())
    assert world.engine.find_token(token) is None
    assert world.engine.active_token("h", "owner") is not None


def test_unknown_household(world):
    with pytest.raises(UnknownHousehold):
        world.engine.handle("nobody", Tick())


def test_the_same_request_twice_changes_state_and_ledger_once(world):
    world.engine.handle("h", OwnerCheckIn(), request_id="r1")
    with world.store.reading() as db:
        rows = len(ledger.entries(db, "h"))
    after = world.engine.load("h")
    world.reopen()
    assert world.engine.handle("h", OwnerCheckIn(), request_id="r1") == (after[1], [])
    with world.store.reading() as db:
        assert len(ledger.entries(db, "h")) == rows


def test_quiet_ticks_are_remembered_but_not_logged(world):
    world.dispatcher(Inbox(world.engine)).run_once("h")
    with world.store.reading() as db:
        rows = len(ledger.entries(db, "h"))
    world.clock.advance(timedelta(hours=1))
    world.engine.handle("h", Tick())
    world.reopen()
    assert world.engine.load("h")[1].last_tick_at == T0 + timedelta(hours=1)
    with world.store.reading() as db:
        assert len(ledger.entries(db, "h")) == rows


def test_a_delivery_is_in_the_ledger_and_in_the_state(world):
    assert not world.engine.load("h")[1].notice_delivered
    world.dispatcher(Inbox(world.engine)).run_once("h")
    assert world.engine.load("h")[1].notice_delivered
    with world.store.reading() as db:
        last = ledger.entries(db, "h")[-1]
    assert last.kind == "Delivered" and last.data["template"] == "owner_check_in"


# --- Outbox ---


@pytest.mark.parametrize("nth", range(2))  # the release writes to two people
@pytest.mark.parametrize("point", ["before_delivery", "after_delivery", "after_record"])
@pytest.mark.parametrize("accepts_key", [True, False])
def test_a_crash_at_any_point_loses_nothing(world, point, nth, accepts_key):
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
    assert len(world.dispatcher(service).run_once("h").sent) == 1
    assert world.dispatcher(service).run_once("h").sent == ()


def test_a_channel_without_a_sink_is_not_reported_as_sent(world):
    report = Dispatcher(world.engine, {}).run_once("h")
    assert (report.sent, report.failed) == ((), 1)
    assert set(world.statuses().values()) == {"PENDING"}


def test_an_unsent_release_message_is_withdrawn_when_the_owner_returns(world):
    world.release()
    world.engine.handle("h", OwnerCheckIn())
    service = Service(True)
    world.dispatcher(service).run_once("h")
    assert not [k for k in service.shown if ":release:" in k]
    assert [k for k in service.shown if ":false-alarm:" in k]


def test_old_unsent_alerts_are_replaced_not_piled_up(world):
    world.pass_time(days=21, minutes=-1)
    world.pass_time(days=2, deliver=False)
    pending = [k for k, s in world.statuses().items() if s == "PENDING" and ":alert-" in k]
    assert len(pending) == 1


KILLED = """
import os, sys
from datetime import datetime, timezone
from core.clock import SimulatedClock
from core.engine import Engine
from core.outbox import Dispatcher
from core.store import Store

class Append:
    accepts_idempotency_key = False
    def deliver(self, message):
        with open(sys.argv[2], "a") as f:
            f.write(message.key + "\\n")

hook = lambda point, key: os._exit(9) if point == sys.argv[3] else None
engine = Engine(Store(sys.argv[1]), SimulatedClock(datetime(2027, 1, 4, 10, tzinfo=timezone.utc)))
Dispatcher(engine, dict.fromkeys(["inbox"], Append()), crash_hook=hook).run_once("h")
"""


def test_a_real_process_kill_leaves_no_lock_behind(world, tmp_path):
    world.store.close()
    log = tmp_path / "delivered.txt"

    def run(point):
        command = [sys.executable, "-c", KILLED, str(world.path), str(log), point]
        return subprocess.run(command, cwd=ROOT, timeout=180).returncode

    assert run("after_delivery") == 9
    assert run("never") == 0
    keys = log.read_text().split()
    assert len(keys) == 2 and len(set(keys)) == 1  # delivered, killed, delivered again
    world.open()
    assert set(world.statuses().values()) == {"SENT"}


@pytest.mark.parametrize("days,phase", [(14, Phase.ACTIVE), (22, Phase.ALERTING),
                                         (24, Phase.AWAITING_CONFIRMATION)])
def test_restore_after_a_lost_owner_answer_resets_the_whole_run(days, phase):
    from core.machine import Held
    w = World(":memory:")
    try:
        old = w.pass_time(days=days)
        assert old.phase is phase and old.missed == (2 if days == 14 else 3)
        contact = w.engine.active_token("h", "contact")
        with w.store.reading() as db:
            snapshot = db.serialize()
        w.engine.handle("h", OwnerCheckIn())
        w.clock.advance(timedelta(days=4, hours=17))
        with w.store.reading() as db:
            db.deserialize(snapshot)
        # A stale POST reaches the restored database before its first scheduled tick.
        stale = ContactConfirm(old.episode)
        reset, actions = w.engine.handle("h", stale)
        assert sum(isinstance(a, Held) for a in actions) == 1
        assert reset.phase is Phase.ACTIVE and reset.missed == 0
        assert not reset.episode and reset.alert_started_at is None
        assert w.engine.active_token("h", "contact") == contact
        assert w.engine.active_token("h", "maya", "family") is None
        assert w.pass_time(days=21, seconds=-1).phase is Phase.ACTIVE
        assert w.pass_time(seconds=1).phase is Phase.ALERTING
        w.pass_time(hours=72, seconds=-1)
        assert w.engine.handle("h", w.confirm())[0].phase is Phase.ALERTING
        w.pass_time(seconds=1)
        assert w.engine.handle("h", stale)[0].phase is Phase.AWAITING_CONFIRMATION
        assert w.engine.handle("h", w.confirm())[0].phase is Phase.RELEASED
    finally:
        w.store.close()


def test_manually_restoring_a_released_copy_can_reopen_a_revoked_link():
    w = World(":memory:")
    try:
        w.release()
        link = w.engine.active_token("h", "maya", "family")
        with w.store.reading() as db:
            snapshot = db.serialize()
        w.engine.handle("h", OwnerCheckIn())
        assert w.engine.find_token(link) is None
        w.clock.advance(timedelta(days=2))
        with w.store.reading() as db:
            db.deserialize(snapshot)
        assert w.engine.handle("h", Tick())[0].phase is Phase.RELEASED
        assert w.engine.find_token(link) is not None
        w.engine.handle("h", OwnerCheckIn())
        assert w.engine.find_token(link) is None
    finally:
        w.store.close()


def test_hold_at_delivery_is_saved_and_does_not_credit_the_old_notice():
    w = World(":memory:")
    try:
        old_contact = w.engine.active_token("h", "contact")
        w.clock.advance(timedelta(hours=3))
        dispatcher = w.dispatcher(Inbox(w.engine))
        dispatcher.run_once("h")
        state = w.engine.load("h")[1]
        assert not state.notice_delivered and state.missed == 0
        assert w.engine.active_token("h", "contact") == old_contact
        with w.store.reading() as db:
            assert any(row.kind == "DeliveryHold" for row in ledger.entries(db, "h"))
        assert len(dispatcher.run_once("h").sent) == 1
        assert w.engine.load("h")[1].notice_delivered
    finally:
        w.store.close()


def test_restore_inside_two_hours_can_hide_an_answer():
    w = World(":memory:")
    try:
        w.pass_time(days=24)
        old = w.confirm()
        with w.store.reading() as db:
            snapshot = db.serialize()
        w.engine.handle("h", OwnerCheckIn())
        w.clock.advance(timedelta(hours=2))
        with w.store.reading() as db:
            db.deserialize(snapshot)
        # Known limit: no external time evidence, so the erased answer is invisible.
        assert w.engine.handle("h", old)[0].phase is Phase.RELEASED
    finally:
        w.store.close()


def test_no_automatic_checkpoint_at_any_transition():
    w = World(":memory:")
    try:
        w.release()
        w.engine.handle("h", OwnerCheckIn())
        with w.store.reading() as db:
            assert not db.execute("SELECT 1 FROM outbox WHERE channel = 'checkpoint'").fetchone()
            assert not any(a["type"] == "RequestCheckpoint" for row in ledger.entries(db, "h")
                           for a in row.data.get("actions", []))
    finally:
        w.store.close()
