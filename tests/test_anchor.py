"""The copy of the ledger's end outside the Sprite: rules R1 to R7 (docs/PROTOCOL.md, M1b)."""

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from core import anchor, ledger
from core.anchor import Anchor, AnchorUnavailable
from core.clock import SimulatedClock
from core.engine import ANCHOR_NOT_REACHED, Engine, Profile
from core.machine import Config, ContactConfirm, ContactDeny, Held, Ignored, OwnerCheckIn, Phase, Tick
from core.outbox import Dispatcher, Inbox
from core.replay import Replay
from core.store import Store
from gateway.anchors import CALL_SECONDS, NAMESPACE, PineconeAnchors
from gateway.client import GatewaySettings, HttpGateway

T0 = datetime(2027, 1, 4, 9, tzinfo=timezone.utc)
HOUR = timedelta(hours=1)


class Outside:
    """One anchor in memory. It stays when the disk goes back."""

    def __init__(self) -> None:
        self.kept: Anchor | None = None
        self.readable = self.writable = True
        self.reply_lost = False
        self.reads = self.writes = 0

    def read(self, household_id):
        self.reads += 1
        if not self.readable:
            raise AnchorUnavailable("read")
        return self.kept

    def write(self, household_id, anchor):
        self.writes += 1
        if not self.writable:
            raise AnchorUnavailable("write")
        self.kept = anchor
        if self.reply_lost:
            raise AnchorUnavailable("reply lost")


class House:
    def __init__(self, anchored=True) -> None:
        self.clock, self.store = SimulatedClock(T0), Store(":memory:")
        self.outside = Outside() if anchored else None
        self.start()
        self.engine.enrol(Config(household_id="h"), Profile("Evelyn", "Ruth"))
        self.after()

    def start(self):
        self.engine = Engine(self.store, self.clock, self.outside)

    def after(self):
        Dispatcher(self.engine, {"inbox": Inbox(self.engine)}).run_once("h")
        self.anchor = self.engine.catch_up("h")

    def wait(self, **time):
        Replay(self.engine, "h").tick_until(self.clock.now() + timedelta(**time), self.after)
        return self

    def tick(self):
        self.clock.advance(HOUR)
        return self.send(Tick())

    def send(self, *events, **options):
        _, actions = self.engine.handle("h", *events, **options)
        self.after()
        return actions

    @property
    def state(self):
        return self.engine.load("h")[1]

    def rows(self):
        with self.store.reading() as db:
            return ledger.entries(db, "h")

    def end(self):
        with self.store.reading() as db:
            return anchor.end_of(db, "h", self.state.phase.value)

    def confirm(self, **options):
        return self.send(ContactConfirm(self.state.episode), **options)

    def copy(self):
        with self.store.reading() as db:
            return db.serialize()

    def restore(self, content):
        with self.store.reading() as db:
            db.deserialize(content)
        self.start()  # a restore starts every process again

    def opened(self):
        self.wait(days=24)
        self.confirm()
        assert self.state.phase is Phase.RELEASED
        return self


@pytest.fixture
def house():
    house = House()
    yield house
    house.store.close()


def reasons(actions):
    return [a.reason for a in actions if isinstance(a, (Held, Ignored))]


def test_the_anchor_follows_the_whole_story_and_quiet_ticks_write_nothing(house):
    assert house.outside.kept == house.end() and house.end().epoch == 1
    writes = house.outside.writes
    house.wait(days=6)
    assert house.outside.writes == writes
    house.opened()
    assert house.outside.kept == house.end() and house.outside.kept.phase == "RELEASED"


# --- R1: a step towards opening needs the anchor first ---


@pytest.mark.parametrize("broken", ["readable", "writable"])
@pytest.mark.parametrize("days, phase, missed", [(7, "ACTIVE", 0), (21, "ACTIVE", 2), (24, "ALERTING", 3)])
def test_without_the_anchor_no_step_forward_and_the_next_tick_tries_again(house, broken, days, phase, missed):
    house.wait(days=days, hours=-1)
    rows = len(house.rows())
    setattr(house.outside, broken, False)
    for _ in range(5):  # longer than the two hours after which a gap would be a hold
        assert house.tick() == []
    assert (house.state.phase.value, house.state.missed) == (phase, missed) and len(house.rows()) == rows
    setattr(house.outside, broken, True)
    house.tick()
    assert (house.state.phase.value, house.state.missed) != (phase, missed)
    assert not any(row.kind == anchor.HELD for row in house.rows()) and house.outside.kept == house.end()


@pytest.mark.parametrize("broken", ["readable", "writable"])
def test_a_confirmation_that_cannot_be_anchored_opens_nothing_and_is_not_remembered(house, broken):
    house.wait(days=24)
    setattr(house.outside, broken, False)
    assert reasons(house.confirm(request_id="form-1")) == [ANCHOR_NOT_REACHED]
    assert house.state.phase is Phase.AWAITING_CONFIRMATION
    setattr(house.outside, broken, True)
    house.wait(days=5)  # the note in the ledger never turns into a confirmation
    assert house.state.phase is Phase.AWAITING_CONFIRMATION
    house.confirm(request_id="form-1")  # the very same form, sent again
    assert house.state.phase is Phase.RELEASED


def test_a_step_whose_anchor_arrived_without_a_reply_ends_in_a_hold_and_not_in_a_release(house):
    house.wait(days=24)
    house.outside.reply_lost = True
    house.confirm()
    assert house.state.phase is Phase.AWAITING_CONFIRMATION and house.outside.kept.phase == "RELEASED"
    house.outside.reply_lost = False
    assert reasons(house.tick()) == ["anchor mismatch"] and house.state.phase is Phase.ACTIVE


# --- R2: a safe step is saved whatever happens ---


@pytest.mark.parametrize("answer", ["owner", "contact"])
def test_an_answer_is_saved_without_the_anchor_which_catches_up_later(house, answer):
    house.wait(days=24)
    house.outside.readable = house.outside.writable = False
    house.send(OwnerCheckIn() if answer == "owner" else ContactDeny(house.state.episode))
    assert house.state.phase is (Phase.ACTIVE if answer == "owner" else Phase.PAUSED)
    assert house.anchor == "unreadable" and house.outside.kept != house.end()
    house.outside.readable = house.outside.writable = True
    house.tick()
    assert house.outside.kept == house.end()


def test_taking_the_release_back_works_without_the_anchor(house):
    house.opened()
    house.outside.readable = house.outside.writable = False
    house.send(OwnerCheckIn())
    assert house.state.phase is Phase.ACTIVE and house.engine.active_token("h", "family-1", "family") is None


# --- R3 and R4: a restored disk is noticed, however young the copy ---


@pytest.mark.parametrize("found_by", ["tick", "contact"])
def test_a_copy_less_than_two_hours_old_is_noticed(house, found_by):
    house.wait(days=24)
    copy, episode = house.copy(), house.state.episode
    house.clock.advance(timedelta(minutes=10))
    house.send(OwnerCheckIn())
    house.clock.advance(timedelta(minutes=10))
    house.restore(copy)
    assert house.state.phase is Phase.AWAITING_CONFIRMATION
    actions = house.tick() if found_by == "tick" else house.send(ContactConfirm(episode))
    assert "anchor mismatch" in reasons(actions)
    assert (house.state.phase, house.state.missed, house.state.episode) == (Phase.ACTIVE, 0, "")
    held = next(row for row in house.rows() if row.kind == anchor.HELD)
    assert held.data["epoch"] == 2 and held.data["actions"][0]["reason"] == "anchor mismatch"
    assert house.outside.kept == house.end()
    assert reasons(house.tick()) == []


def test_an_answer_given_after_the_restore_does_not_hide_it(house):
    house.wait(days=24)
    copy = house.copy()
    house.clock.advance(timedelta(minutes=10))
    house.send(ContactDeny(house.state.episode))
    evidence = house.outside.kept
    house.restore(copy)
    house.clock.advance(timedelta(minutes=10))
    house.send(OwnerCheckIn())
    assert house.anchor == "mismatch" and house.outside.kept == evidence
    assert reasons(house.tick()) == ["anchor mismatch"]


def test_a_ledger_that_went_on_after_the_restore_is_still_found_out(house):
    house.wait(days=2)
    copy = house.copy()
    house.send(OwnerCheckIn())
    house.restore(copy)
    house.outside.readable = False
    for _ in range(3):  # other rows with the same numbers
        house.clock.advance(timedelta(minutes=5))
        house.send(OwnerCheckIn())
    house.outside.readable = True
    assert house.end().seq > house.outside.kept.seq
    assert reasons(house.tick()) == ["anchor mismatch"]


def test_a_copy_from_before_the_first_anchor_or_before_a_hold_is_noticed(house):
    lost = House()
    lost.outside.kept = house.outside.kept
    with lost.store.transaction() as db:
        lost.engine._agreed.clear()
        assert anchor.compare(db, "h", replace(house.end(), epoch=5)) is anchor.Finding.MISMATCH
    never = Store(":memory:")
    engine = Engine(never, house.clock, house.outside)
    engine.enrol(Config(household_id="h"), Profile("Evelyn", "Ruth"))
    assert engine.catch_up("h") == "mismatch"
    never.close(), lost.store.close()


def test_a_missing_anchor_is_a_mismatch_once_there_was_one(house):
    house.outside.kept = None
    house.wait(minutes=59)
    assert reasons(house.tick()) == ["anchor mismatch"]
    assert house.outside.kept == house.end() and reasons(house.tick()) == []


def test_a_hold_whose_anchor_cannot_be_written_is_caught_up_later(house):
    house.wait(days=2)
    copy = house.copy()
    house.send(OwnerCheckIn())
    house.restore(copy)
    house.outside.writable = False
    assert reasons(house.tick()) == ["anchor mismatch"]
    house.outside.writable = True
    assert reasons(house.tick()) == [] and house.outside.kept == house.end() and house.end().epoch == 2


# --- R5 and R7: a binder that is already open ---


def open_copy_after_a_withdrawal(house):
    house.opened()
    copy = house.copy()
    house.clock.advance(timedelta(minutes=10))
    house.send(OwnerCheckIn())
    house.clock.advance(timedelta(minutes=10))
    house.restore(copy)
    assert house.state.phase is Phase.RELEASED and house.engine.active_token("h", "family-1", "family")


@pytest.mark.parametrize("found_by", ["tick", "family"])
def test_a_binder_opened_again_by_a_restore_is_closed_and_never_shown(house, found_by):
    open_copy_after_a_withdrawal(house)
    if found_by == "tick":
        house.tick()
    else:
        shown, actions = house.engine.family_may_read("h")
        assert not shown and reasons(actions) == ["anchor mismatch"]
    assert house.state.phase is Phase.ACTIVE and house.engine.active_token("h", "family-1", "family") is None
    assert not house.engine.family_may_read("h")[0]


def test_while_the_anchor_cannot_be_read_the_binder_is_not_shown_but_stays_open(house):
    house.opened()
    assert house.engine.family_may_read("h") == (True, [])
    house.outside.readable = False
    assert house.engine.family_may_read("h") == (False, [])
    house.wait(days=3)
    assert house.state.phase is Phase.RELEASED
    house.outside.readable = True
    assert house.engine.family_may_read("h") == (True, [])


def closed_without_the_anchor(house):
    house.outside.readable = house.outside.writable = False
    house.send(OwnerCheckIn())
    assert house.state.phase is Phase.ACTIVE and house.outside.kept.phase == "RELEASED"
    house.outside.readable = house.outside.writable = True


def another_row_reaches_the_anchor(house):
    house.wait(days=24)
    house.engine.handle("h", ContactConfirm(house.state.episode))
    house.engine.catch_up("h")
    copy = house.copy()
    house.after()  # the family's letter is delivered
    return copy


def a_second_opening_reaches_the_anchor(house):
    copy = house.opened().copy()
    house.send(OwnerCheckIn())
    house.wait(days=32)  # the week of the answer does not count
    house.confirm()
    return copy


@pytest.mark.parametrize("found_by", ["tick", "family"])
@pytest.mark.parametrize("copied", [another_row_reaches_the_anchor, a_second_opening_reaches_the_anchor])
def test_open_on_both_sides_is_no_proof_that_nobody_closed_it(house, copied, found_by):
    """The owner's last press never reached the anchor, but something else did after the copy was made."""
    copy = copied(house)
    assert house.state.phase is Phase.RELEASED
    closed_without_the_anchor(house)
    house.restore(copy)
    assert house.state.phase is Phase.RELEASED and house.outside.kept.phase == "RELEASED"
    if found_by == "tick":
        assert reasons(house.tick()) == ["anchor mismatch"]
    else:
        shown, actions = house.engine.family_may_read("h")
        assert not shown and reasons(actions) == ["anchor mismatch"]
        house.after()
    assert house.state.phase is Phase.ACTIVE and house.engine.active_token("h", "family-1", "family") is None
    assert not house.engine.family_may_read("h")[0]
    assert [row.kind for row in house.rows()].count(anchor.HELD) == 1
    assert not any(row.kind == anchor.REALIGNED for row in house.rows())
    assert house.outside.kept == house.end()


def test_a_restore_closes_a_binder_that_was_rightly_open_too(house):
    """The price of the rule above: the family has to wait for a new round."""
    house.restore(another_row_reaches_the_anchor(house))
    assert reasons(house.tick()) == ["anchor mismatch"] and house.state.phase is Phase.ACTIVE
    house.opened()
    assert house.engine.family_may_read("h") == (True, [])


def test_a_row_that_the_older_rule_wrote_still_carries_its_epoch(house):
    with house.store.transaction() as db:
        ledger.append(db, "h", house.clock.now(), anchor.REALIGNED, {"epoch": 4})
    assert house.end().epoch == 4 and house.engine.catch_up("h") == "same"


@pytest.mark.parametrize("hours", [0, 10])
def test_the_known_limit_a_closing_that_never_reached_the_anchor(house, hours):
    """Since the copy nothing reached the anchor, so nothing can miss it, however old the copy is.

    The binder is open again, and nothing tells the owner. See the design's known limits.
    """
    house.opened()
    copy = house.copy()
    house.outside.readable = house.outside.writable = False
    house.wait(hours=hours)
    closed_without_the_anchor(house)
    house.restore(copy)
    letters = len(house.rows())
    house.wait(days=30)
    assert house.state.phase is Phase.RELEASED and house.engine.family_may_read("h") == (True, [])
    assert len(house.rows()) == letters
    house.send(OwnerCheckIn())
    assert house.state.phase is Phase.ACTIVE and house.anchor == "same"


def without_connection(house):
    """The same disk in a process that was started without the connection."""
    house.engine = Engine(house.store, house.clock)
    return house


@pytest.mark.parametrize("days, phase", [
    (7, Phase.ACTIVE), (21, Phase.ACTIVE), (24, Phase.ALERTING),
])
def test_a_ledger_that_had_an_anchor_does_not_move_on_without_the_connection(house, days, phase):
    house.wait(days=days, hours=-1)
    before, reads = house.state, house.outside.reads
    assert before.phase is phase
    without_connection(house)
    house.wait(hours=30).after()
    assert (house.state.phase, house.state.missed) == (before.phase, before.missed)
    assert house.anchor == "not connected" and house.outside.reads == reads
    house.start()  # the connection is back
    house.wait(hours=2).after()
    assert (house.state.phase, house.state.missed) != (before.phase, before.missed) and house.anchor == "same"


def test_a_confirmation_without_the_connection_opens_nothing(house):
    house.wait(days=24)
    without_connection(house)
    assert reasons(house.confirm()) == [ANCHOR_NOT_REACHED]
    assert house.state.phase is Phase.AWAITING_CONFIRMATION
    house.start()
    house.confirm()
    assert house.state.phase is Phase.RELEASED


def test_an_open_binder_is_not_shown_without_the_connection_and_the_owner_can_close_it(house):
    house.opened()
    without_connection(house)
    assert house.engine.family_may_read("h") == (False, [])
    assert house.state.phase is Phase.RELEASED
    house.send(OwnerCheckIn())
    assert house.state.phase is Phase.ACTIVE


def test_a_ledger_that_never_had_an_anchor_works_without_one():
    house = House(anchored=False)
    try:
        assert house.anchor == "not used"
        house.opened()
        assert house.engine.family_may_read("h") == (True, []) and house.anchor == "not used"
    finally:
        house.store.close()


# --- Pinecone ---


class Pinecone:
    def __init__(self, *failures):
        self.records, self.failures, self.requests, self.now = {}, list(failures), [], 0.0

    def __call__(self, request):
        self.requests.append(request)
        self.now += 0.1
        if self.failures:
            failure = self.failures.pop(0)
            if failure == "slow":
                self.now += CALL_SECONDS
                raise httpx.ReadTimeout("slow", request=request)
            return httpx.Response(failure, text="private text")
        if request.method == "GET":
            assert request.url.params["namespace"] == NAMESPACE
            id = request.url.params["ids"]
            return httpx.Response(200, json={"vectors": {id: self.records[id]} if id in self.records else {}})
        body = json.loads(request.content)
        assert body["namespace"] == NAMESPACE
        for record in body["vectors"]:
            numbers = {k: float(v) if isinstance(v, int) else v for k, v in record["metadata"].items()}
            self.records[record["id"]] = record | {"metadata": numbers}  # Pinecone keeps every number as a float
        return httpx.Response(200, json={"upsertedCount": 1})

    def anchors(self):
        settings = GatewaySettings("http://gateway/{provider}/{connection_id}/{path}", {"pinecone": "c"})
        return PineconeAnchors(HttpGateway(settings, transport=httpx.MockTransport(self)),
                               sleep=lambda s: setattr(self, "now", self.now + s), clock=lambda: self.now)


AN_ANCHOR = Anchor(2, 17, "a" * 64, "ACTIVE", "2027-01-04T09:00:00+00:00")


def test_an_anchor_comes_back_from_pinecone_as_it_was():
    service = Pinecone(503, "slow")
    anchors = service.anchors()
    assert anchors.read("h") is None
    anchors.write("h", AN_ANCHOR)
    assert anchors.read("h") == AN_ANCHOR and anchors.read("other") is None


@pytest.mark.parametrize("failure, seconds, most_calls", [("slow", 2, 1), ("slow", 6, 4), (503, 2, 3), (403, 6, 1)])
def test_calls_stop_within_the_time_given(failure, seconds, most_calls):
    service = Pinecone(*[failure] * 50)
    anchors = service.anchors()
    with anchors.within(seconds), pytest.raises(AnchorUnavailable) as error:
        anchors.read("h")
    assert 1 <= len(service.requests) <= most_calls and service.now <= seconds + 0.5
    assert "private" not in str(error.value)


@pytest.mark.parametrize("reply", [{}, {"vectors": {"h": {}}}, {"vectors": {"h": {"metadata": {"seq": "x"}}}}, []])
def test_a_reply_that_cannot_be_read_is_not_taken_for_a_missing_anchor(reply):
    service = Pinecone()
    service.__class__ = type("Odd", (Pinecone,), {"__call__": lambda self, request: httpx.Response(200, json=reply)})
    with pytest.raises(AnchorUnavailable):
        service.anchors().read("h")
