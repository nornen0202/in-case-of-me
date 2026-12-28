"""An answer that the copy outside did not hear of within the request is brought there afterwards.

Nothing here depends on how fast the computer is: time passes only when a test says so.
"""

import threading
from datetime import timedelta

import pytest

from app import follower as module
from core import anchor, ledger
from core.machine import Phase
from tests.test_app import Home, Outside, disk, go_back, press


class Slow(Outside):
    """Like Outside, with a clock of its own. `refuse` calls fail, or a gate holds them up."""

    def __init__(self):
        super().__init__()
        self.time, self.gate, self.waiting = 0.0, None, threading.Event()
        self._clock = lambda: self.time
        self._sleep = self.pass_time
        self.in_background = lambda: False

    def pass_time(self, seconds):
        self.time += seconds

    def request(self, *args, **options):
        if self.gate and self.in_background() and args[0] == "GET":
            self.waiting.set()
            assert self.gate.wait(20)
        return super().request(*args, **options)


def fails_with_502(outside):
    from gateway.client import GatewayError

    def request(*args, **options):
        raise GatewayError("pinecone", "HTTP 502", 502)

    return request


@pytest.fixture
def home(tmp_path):
    outside = Slow()
    home = Home(tmp_path, outside)
    home.outside = outside
    home.engine.catch_up("winters")
    home.follower = home.client.app.state.follower
    home.follower._clock = lambda: outside.time
    home.follower._pause = outside.pass_time
    # Requests run in threads of their own too, so the background one has to be asked for by name.
    outside.in_background = lambda: threading.current_thread() is home.follower._threads.get("winters")
    yield home
    if outside.gate:
        outside.gate.set()
    home.follower.close()


def opened(home):
    home.pass_days(24)
    press(home.client, f"/c/{home.token('contact')}", answer="cannot_answer", episode=home.state().episode)
    assert home.state().phase is Phase.RELEASED
    return f"/f/{home.token('daniel')}"


def slow_delivery(home, monkeypatch, seconds):
    """The request loses this much time between saving the answer and writing it outside."""
    from core.outbox import Dispatcher

    works = Dispatcher.run_once
    monkeypatch.setattr(Dispatcher, "run_once", lambda self, h: (home.outside.pass_time(seconds), works(self, h))[1])


def test_an_answer_that_came_too_late_for_its_request_still_gets_outside_without_a_tick(home, monkeypatch):
    link = opened(home)
    copy = disk(home)
    home.clock.advance(timedelta(minutes=10))
    slow_delivery(home, monkeypatch, 0.7)
    assert press(home.client, f"/o/{home.token('owner')}").status_code == 303
    assert home.state().phase is Phase.ACTIVE
    home.follower.wait(20)
    assert home.outside.read("winters").phase == "ACTIVE"
    go_back(home, copy)
    assert home.state().phase is Phase.RELEASED  # the disk has forgotten the answer
    assert home.client.get(link).status_code == 404
    assert home.state().phase is Phase.ACTIVE


def test_without_the_second_try_that_restore_would_go_unnoticed(home, monkeypatch):
    """The window that this closes."""
    link = opened(home)
    copy = disk(home)
    home.clock.advance(timedelta(minutes=10))
    slow_delivery(home, monkeypatch, 0.7)
    monkeypatch.setattr(home.follower, "follow_up", lambda *a: None)
    press(home.client, f"/o/{home.token('owner')}")
    assert home.outside.read("winters").phase == "RELEASED"
    go_back(home, copy)
    assert home.client.get(link).status_code == 200


def test_nobody_waits_while_the_connection_does_not_answer(home):
    """The answer is saved and replied to at once, and others can write."""
    home.pass_days(24)
    works = home.outside.request
    home.outside.gate = threading.Event()

    def held_up(*args, **options):
        if not home.outside.in_background():
            return fails_with_502(home.outside)()
        return works(*args, **options)

    home.outside.request = held_up
    assert press(home.client, f"/o/{home.token('owner')}").status_code == 303
    assert home.state().answered_this_cycle
    assert home.outside.waiting.wait(20)  # the background work now waits for its reply
    with home.engine.store.transaction() as db:  # from another connection to the same file, as a tick would
        db.execute("INSERT INTO requests VALUES ('winters', 'written-meanwhile')")
    assert press(home.client, f"/o/{home.token('owner')}").status_code == 303
    assert home.outside.kept["winters"]["metadata"]["phase"] != "ACTIVE"
    home.outside.gate.set()
    home.follower.wait(20)
    assert home.outside.kept["winters"]["metadata"]["phase"] == "ACTIVE"
    with home.engine.store.reading() as db:
        assert home.outside.kept["winters"]["metadata"]["seq"] == ledger.entries(db, "winters")[-1].seq


@pytest.mark.parametrize("read, write", [(0.6, 0.2), (1.4, 1.4)])
def test_slow_calls_that_do_not_fit_into_the_request_fit_into_the_work_after_it(home, read, write):
    """A call starts only if 1.5 seconds are left, so within 2 seconds there is no write after a slow read."""
    home.pass_days(24)
    works, writes = home.outside.request, []

    def slow(method, *args, **options):
        home.outside.pass_time(read if method == "GET" else write)
        if method == "POST":
            writes.append(home.outside.in_background())
        return works(method, *args, **options)

    home.outside.request = slow
    said, follow_up = [], home.follower.follow_up
    home.follower.follow_up = lambda household, outside: (said.append(outside), follow_up(household, outside))
    assert press(home.client, f"/o/{home.token('owner')}").status_code == 303
    home.follower.wait(20)
    assert said == ["behind"] and writes == [True]
    assert home.engine.catch_up("winters") == "same" and home.outside.read("winters").phase == "ACTIVE"


def test_it_gives_up_after_thirty_seconds_and_the_next_tick_finishes(home):
    home.pass_days(24)
    works, home.outside.request = home.outside.request, fails_with_502(home.outside)
    before = home.outside.time
    press(home.client, f"/o/{home.token('owner')}")
    home.follower.wait(20)
    assert module.KEEP_TRYING_SECONDS <= home.outside.time - before < module.KEEP_TRYING_SECONDS + 6
    assert home.state().phase is Phase.ACTIVE and not home.follower._again
    home.outside.request = works
    assert home.outside.read("winters").phase == "AWAITING_CONFIRMATION"
    home.pass_days(1 / 24)
    assert home.engine.catch_up("winters") == "same" and home.outside.read("winters").phase == "ACTIVE"


def test_one_worker_for_a_household_and_a_new_answer_is_not_forgotten(home, monkeypatch):
    rounds, go_on, started = [], threading.Event(), threading.Event()

    def round_(household):
        rounds.append(household)
        started.set()
        assert go_on.wait(20)

    monkeypatch.setattr(home.follower, "_try_until_it_fits", round_)
    home.follower.follow_up("winters", "behind")
    assert started.wait(20)
    first = home.follower._threads["winters"]
    home.follower.follow_up("winters", "unreadable")
    home.follower.follow_up("winters", "behind")
    assert home.follower._threads["winters"] is first
    go_on.set()
    home.follower.wait(20)
    assert rounds == ["winters", "winters"]  # once more for what came in meanwhile, however often


@pytest.mark.parametrize("outside", ["same", "mismatch", "not used", "not connected"])
def test_everything_else_is_left_to_the_next_tick(home, outside):
    home.follower.follow_up("winters", outside)
    assert not home.follower._threads


def test_a_mismatch_found_on_the_way_is_left_alone(home, monkeypatch):
    home.pass_days(24)
    copy = disk(home)
    home.clock.advance(timedelta(minutes=10))
    press(home.client, f"/o/{home.token('owner')}")
    go_back(home, copy)
    before = home.outside.read("winters")
    home.client.app.state.follower.follow_up("winters", "behind")
    home.client.app.state.follower.wait(20)
    assert home.outside.read("winters") == before
    with home.engine.store.reading() as db:
        assert anchor.HELD not in [e.kind for e in ledger.entries(db, "winters")]


def test_a_closing_found_by_a_family_visit_is_followed_up_too(home):
    link = opened(home)
    copy = disk(home)
    home.clock.advance(timedelta(minutes=10))
    press(home.client, f"/o/{home.token('owner')}")
    home.follower.wait(20)
    go_back(home, copy)
    works, writes = home.outside.request, []

    def first_write_fails(method, *args, **options):
        if method == "POST" and threading.current_thread() is not home_worker():
            writes.append(method)
            home.outside.pass_time(2)
            return fails_with_502(home.outside)()
        return works(method, *args, **options)

    fresh = home.client.app.state.follower
    fresh._clock, fresh._pause = (lambda: home.outside.time), home.outside.pass_time
    home_worker = lambda: fresh._threads.get("winters")
    home.outside.request = first_write_fails
    assert home.client.get(link).status_code == 404 and writes
    fresh.wait(20)
    with home.engine.store.reading() as db:
        end = anchor.end_of(db, "winters", "ACTIVE")
    assert home.outside.read("winters") == end and end.epoch == 2


def test_public_pages_and_the_try_it_page_start_nothing(home):
    home.outside.works = False
    client = home.client
    for path in ("/", "/proof", "/healthz", "/demo", "/o/a-guess", "/f/a-guess"):
        client.get(path)
    client.get("/demo")
    press(client, "/demo/skip", days=24)
    press(client, "/demo/checkpoint", action="save")
    press(client, "/demo/act", action="check_in")
    press(client, "/demo/checkpoint", action="restore")
    client.get("/demo/binder"), client.post("/demo/show")
    assert not home.follower._threads
