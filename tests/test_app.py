import json
import re
import sqlite3
import threading
from contextlib import closing
from datetime import datetime, timedelta, timezone
from html import unescape
from itertools import count
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app import manage
from app.main import create_app
from app.paper import draw
from app.record import RecordFile
from app.settings import Settings
from binder.documents import split
from binder.desk import Desk
from binder.model import FreeModel
from binder.search import PineconeSearch, WordSearch
from binder.sources import LocalFolder
from core import anchor, ledger
from core.clock import SimulatedClock
from core.engine import Engine
from core.machine import ContactConfirm, Phase
from core.outbox import Dispatcher, Inbox
from core.replay import Replay
from core.store import Store
from demo.sessions import MAX_WAITING, Busy, DemoSessions, NoRoom, _delete
from gateway.anchors import PineconeAnchors
from gateway.client import GatewayError, HttpGateway

T0 = datetime(2027, 1, 4, 9, tzinfo=timezone.utc)
FRESH = (f"request-{n}" for n in count())


def press(client, url, **data):
    """Send a form that was opened just now. The longest skip is three weeks, so a longer one is two forms."""
    if url == "/demo/skip" and type(data.get("days")) is int and data["days"] > 21:
        press(client, url, days=21)
        data["days"] -= 21
    return client.post(url, data={"request_id": next(FRESH)} | data)


def hidden(page, name):
    return re.search(rf'name="{name}" value="([^"]*)"', page.text).group(1)


ROOT = Path(__file__).parent.parent
EXAMPLE = ROOT / "ops" / "household.example.json"
BUTTONS = json.loads((ROOT / "demo" / "answers.json").read_text(encoding="utf-8"))


class Home:
    def __init__(self, tmp_path, anchors=None):
        self.settings = Settings(data_dir=tmp_path)
        self.clock = SimulatedClock(T0)
        Store(self.settings.demo_database, disposable=True, create=True).close()
        self.engine = Engine(Store(self.settings.database, create=True), self.clock, anchors)
        example = tmp_path / "synthetic.json"
        example.write_text(json.dumps({
            "household_id": "winters", "owner_name": "Example", "contact_name": "Other",
            "family": {"daniel": "Sample"},
        }), encoding="utf-8")
        manage.init(self.engine, example)
        self.client = TestClient(create_app(self.settings, clock=self.clock, anchors=anchors), follow_redirects=False)
        self.demo = self.client.app.state.demo

    def token(self, who):
        role = who if who in ("owner", "contact") else "family"
        return self.engine.active_token("winters", who, role)

    def state(self):
        return self.engine.load("winters")[1]

    def pass_days(self, *days):
        dispatcher = Dispatcher(self.engine, {"inbox": Inbox(self.engine)})

        def deliver():
            dispatcher.run_once("winters")

        deliver()
        Replay(self.engine, "winters").tick_until(self.clock.now() + timedelta(days=sum(days)), deliver)


@pytest.fixture
def home(tmp_path, monkeypatch):
    folder = tmp_path / "binder"
    folder.mkdir()
    (folder / "01-first-things-to-do.md").write_text("# Example\n\nCall Ruth first.", encoding="utf-8")
    monkeypatch.setattr("app.main.DEMO_BINDER", folder)
    return Home(tmp_path)


def test_healthz_names_the_deployed_commit(tmp_path, monkeypatch):
    monkeypatch.setattr("app.main.COMMIT", tmp_path / "COMMIT")
    assert Home(tmp_path).client.get("/healthz").json() == {"ok": True, "commit": None}
    (tmp_path / "COMMIT").write_text("0123456789abcdef0123456789abcdef01234567")
    assert TestClient(create_app(Settings(data_dir=tmp_path))).get("/healthz").json() == {"ok": True, "commit": "0123456"}


def test_opening_the_link_is_not_a_check_in_but_pressing_the_button_is(home):
    home.pass_days(7, 7)
    url = f"/o/{home.token('owner')}"
    before = home.state()
    for method in ("GET", "HEAD"):
        home.client.request(method, url)
    assert home.client.get(url).status_code == 200
    assert home.client.get(url + "?done=1").status_code == 200
    assert home.state() == before and before.missed == 2
    reply = press(home.client, url)
    assert reply.status_code == 303
    assert home.state().missed == 0 and home.state().answered_this_cycle


def test_each_token_opens_only_its_own_page(home):
    owner, contact = home.token("owner"), home.token("contact")
    assert owner != contact
    for url in (f"/c/{owner}", f"/f/{owner}", f"/o/{contact}", f"/f/{contact}", "/o/guess"):
        assert home.client.get(url).status_code == 404
        assert home.client.post(url).status_code in (404, 405, 422)
    assert home.state().phase is Phase.ACTIVE


def test_contact_buttons_appear_only_when_asked_and_release_the_binder(home):
    url = f"/c/{home.token('contact')}"
    assert "<button" not in home.client.get(url).text
    assert press(home.client, url, answer="cannot_answer").status_code == 422
    assert home.state().phase is Phase.ACTIVE  # too early: recorded only
    home.pass_days(7, 7, 7, 3)
    assert "<button" in home.client.get(url).text
    assert press(home.client, url, answer="nonsense", episode="x").status_code == 422
    episode = hidden(home.client.get(url), "episode")
    assert press(home.client, url, answer="cannot_answer", episode=episode).status_code == 303
    assert home.state().phase is Phase.RELEASED


def test_family_link_stops_working_when_the_owner_returns(home):
    home.pass_days(7, 7, 7, 3)
    home.engine.handle("winters", ContactConfirm(home.state().episode))
    url = f"/f/{home.token('daniel')}"
    assert home.client.get(url).status_code == 200
    press(home.client, f"/o/{home.token('owner')}")
    assert home.client.get(url).status_code == 404


def test_token_pages_do_not_leak_their_address(home):
    headers = home.client.get(f"/o/{home.token('owner')}").headers
    assert headers["referrer-policy"] == "no-referrer"
    assert headers["cache-control"] == "no-store" and "noindex" in headers["x-robots-tag"]


# --- Demo ---


def phase(client):
    return re.search(r'data-phase="(\w+)"', client.get("/demo").text).group(1)


def test_demo_goes_all_the_way_to_the_binder(home):
    client = home.client
    page = client.get("/demo").text
    assert "Nothing is sent to anyone" in page and "Are you there?" in page
    assert client.get("/demo/binder").status_code == 403
    press(client, "/demo/skip", days=21)
    assert phase(client) == "ALERTING"
    episode = hidden(client.get("/demo"), "episode")
    press(client, "/demo/act", action="confirm", episode=episode)
    assert phase(client) == "ALERTING"
    assert "grace period has not ended" in client.get("/demo").text
    press(client, "/demo/skip", days=3)
    assert phase(client) == "AWAITING_CONFIRMATION"
    episode = hidden(client.get("/demo"), "episode")
    press(client, "/demo/act", action="confirm", episode=episode)
    assert phase(client) == "RELEASED"
    assert "family binder is open to you" in client.get("/demo").text
    page = client.get("/demo/binder", params={"document": "01-first-things-to-do.md"}).text
    assert "Call Ruth first" in page
    press(client, "/demo/act", action="check_in")
    assert phase(client) == "ACTIVE" and client.get("/demo/binder").status_code == 403


def test_demo_visitors_do_not_share_anything(home):
    other = TestClient(home.client.app, follow_redirects=False)
    assert phase(home.client) == phase(other) == "ACTIVE"
    press(home.client, "/demo/skip", days=21)
    assert phase(home.client) == "ALERTING" and phase(other) == "ACTIVE"
    assert home.state().phase is Phase.ACTIVE  # and the real household is untouched


def test_demo_rejects_odd_input_and_ended_sessions(home):
    client = home.client
    for days in ("0", "-1", "22", "x"):
        assert press(client, "/demo/skip", days=days).status_code == 422
    assert press(client, "/demo/act", action="release").status_code == 422
    assert client.get("/demo/skip").status_code == 405
    assert not client.cookies  # nothing of this made a copy
    press(client, "/demo/skip", days=42)
    assert phase(client) != "ACTIVE"
    client.post("/demo/restart")
    assert phase(client) == "ACTIVE" and not client.cookies


# --- Commands ---


def test_tick_command_delivers_and_retries(home, capsys):
    class Flaky:
        accepts_idempotency_key = True
        calls = 0

        def deliver(self, message):
            self.calls += 1
            if self.calls == 1:
                raise ConnectionError

    waits = []
    assert manage.tick(home.engine, {"inbox": Flaky()}, sleep=waits.append) == 0
    assert waits == [2]
    Replay(home.engine, "winters").tick_until(home.clock.now() + timedelta(days=7), lambda: None)
    assert manage.tick(home.engine, {}) == 1  # nothing configured: still waiting, and says so
    assert "1 still waiting" in capsys.readouterr().out
    assert manage.status(home.engine)


def test_example_household_uses_reserved_addresses():
    raw = json.loads(EXAMPLE.read_text(encoding="utf-8"))
    emails = [a["email"] for a in raw["addresses"].values()]
    assert emails and all(e.endswith(".example") for e in emails)


def test_hold_ends_the_old_form_but_the_contacts_link_keeps_working(home):
    home.pass_days(24)
    url = f"/c/{home.token('contact')}"
    old = {"answer": "cannot_answer", "episode": home.state().episode}
    home.clock.advance(timedelta(hours=3))
    assert press(home.client, url, **old).status_code == 303
    assert home.state().phase is Phase.ACTIVE and home.state().missed == 0 and not home.state().episode
    page = home.client.get(url)
    assert page.status_code == 200 and "<button" not in page.text
    home.pass_days(24)
    assert press(home.client, url, **old).status_code == 303
    assert home.state().phase is Phase.AWAITING_CONFIRMATION
    assert home.token("daniel") is None
    assert press(home.client, url, **old | {"episode": home.state().episode}).status_code == 303
    assert home.state().phase is Phase.RELEASED


# --- One form, one change ---


def rows(engine):
    with engine.store.reading() as db:
        return db.execute("SELECT count(*) FROM ledger").fetchone()[0]


def test_the_same_form_sent_twice_changes_things_once(home):
    home.pass_days(24)
    url = f"/c/{home.token('contact')}"
    form = {"answer": "cannot_answer", "episode": home.state().episode, "request_id": hidden(home.client.get(url), "request_id")}
    assert home.client.post(url, data=form).status_code == 303
    after, written = home.state(), rows(home.engine)
    assert after.phase is Phase.RELEASED
    assert home.client.post(url, data=form).status_code == 303
    assert (home.state(), rows(home.engine)) == (after, written)


def test_a_form_without_an_id_is_refused(home):
    for url in (f"/o/{home.token('owner')}", f"/c/{home.token('contact')}"):
        assert home.client.post(url, data={"answer": "is_fine", "episode": "x"}).status_code == 422
    home.client.get("/demo")
    assert home.client.post("/demo/skip", data={"days": 7}).status_code == 422
    assert home.client.post("/demo/act", data={"action": "check_in"}).status_code == 422


def test_every_form_that_changes_something_carries_a_fresh_id(home):
    pages = [home.client.get(u).text for u in ("/demo", "/demo", f"/o/{home.token('owner')}")]
    ids = [i for page in pages for i in re.findall(r'name="request_id" value="([^"]+)"', page)]
    assert len(ids) == len(set(ids)) == 5 + 5 + 1


def test_a_double_click_on_skip_moves_the_clock_once(home):
    client = home.client
    form = {"days": 7, "request_id": hidden(client.get("/demo"), "request_id")}
    client.post("/demo/skip", data=form)
    client.post("/demo/skip", data=form)
    assert "day 7<" in client.get("/demo").text


# --- Inboxes ---


def test_messages_appear_only_in_the_inbox_they_are_for(home):
    home.pass_days(24)
    owner, contact = (home.client.get(f"/{p}/{home.token(w)}").text for p, w in (("o", "owner"), ("c", "contact")))
    member_url = f"/i/{home.engine.active_token('winters', 'daniel', 'member')}"
    assert "Please check in" in owner and "Is Example all right?" not in owner
    assert "Is Example all right?" in contact and "Please check in" not in contact
    assert "No messages." in home.client.get(member_url).text


def test_a_family_member_finds_the_binder_link_only_while_it_is_open(home):
    member = home.engine.active_token("winters", "daniel", "member")
    find = lambda: re.search(r'href="(/f/[^"]+)"', home.client.get(f"/i/{member}").text)
    home.pass_days(24)
    assert find() is None
    press(home.client, f"/c/{home.token('contact')}", answer="cannot_answer", episode=home.state().episode)
    link = find().group(1)
    assert home.client.get(link).status_code == 200
    press(home.client, f"/o/{home.token('owner')}")
    assert find() is None and home.client.get(link).status_code == 404
    assert "is all right" in home.client.get(f"/i/{member}").text


# --- With the copy of the ledger's end outside ---


class Outside(PineconeAnchors):
    """A store in memory that can fail. No time passes, so a busy computer cannot use up the limits."""

    def __init__(self):
        self.kept, self.works = {}, True
        super().__init__(self, clock=lambda: 0.0)

    def request(self, method, provider, path, *, params=None, json=None, headers=None):
        if not self.works:
            raise GatewayError(provider, "HTTP 403", 403)
        if method == "GET":
            found = {i: r for i, r in self.kept.items() if i == params["ids"]}
            return httpx.Response(200, json={"vectors": found})
        self.kept |= {r["id"]: r for r in json["vectors"]}
        return httpx.Response(200, json={})


@pytest.fixture
def anchored(tmp_path):
    outside = Outside()
    home = Home(tmp_path, outside)
    home.outside = outside
    home.engine.catch_up("winters")
    return home


def disk(home):
    with home.engine.store.reading() as db:
        return db.serialize()


def go_back(home, content):
    """Restore the disk. Every process starts again after that."""
    with home.engine.store.reading() as db, closing(sqlite3.connect(":memory:")) as copy:
        copy.deserialize(content)
        copy.backup(db)
    home.engine._agreed.clear()
    home.client = TestClient(create_app(home.settings, clock=home.clock, anchors=home.outside), follow_redirects=False)


def test_a_contact_is_asked_to_press_again_while_the_anchor_is_out_of_reach(anchored):
    home = anchored
    home.pass_days(24)
    url = f"/c/{home.token('contact')}"
    form = {"answer": "cannot_answer", "episode": home.state().episode, "request_id": "the-same-form"}
    home.outside.works = False
    reply = home.client.post(url, data=form)
    page = home.client.get(reply.headers["location"]).text
    assert "The binder is not open yet." in page and 'value="cannot_answer"' in page
    assert home.state().phase is Phase.AWAITING_CONFIRMATION and home.token("daniel") is None
    home.outside.works = True
    assert home.client.post(url, data=form).headers["location"] == url
    assert home.state().phase is Phase.RELEASED
    assert "not open yet" not in home.client.get(url).text


def test_the_owners_answer_counts_even_if_the_anchor_is_out_of_reach(anchored):
    home = anchored
    home.pass_days(24)
    home.outside.works = False
    assert press(home.client, f"/o/{home.token('owner')}").status_code == 303
    assert home.state().phase is Phase.ACTIVE and home.state().answered_this_cycle


def test_the_family_reads_only_while_the_anchor_fits(anchored):
    home = anchored
    home.pass_days(24)
    press(home.client, f"/c/{home.token('contact')}", answer="cannot_answer", episode=home.state().episode)
    link = f"/f/{home.token('daniel')}"
    assert home.client.get(link).status_code == 200
    home.outside.works = False
    blocked = home.client.get(link)
    assert blocked.status_code == 503 and "cannot be shown right now" in blocked.text and "prepared this" not in blocked.text
    home.outside.works = True
    assert home.client.get(link).status_code == 200
    # The owner takes it back, and then the disk goes back to when it was open.
    copy = disk(home)
    home.clock.advance(timedelta(minutes=10))
    press(home.client, f"/o/{home.token('owner')}")
    assert home.client.get(link).status_code == 404
    home.clock.advance(timedelta(minutes=10))
    go_back(home, copy)
    assert home.state().phase is Phase.RELEASED and home.token("daniel") == link[3:]
    assert home.client.get(link).status_code == 404
    assert home.state().phase is Phase.ACTIVE
    assert home.engine.catch_up("winters") == "same"


def test_every_request_for_the_binder_passes_the_same_gate(anchored):
    home = anchored
    home.pass_days(24)
    press(home.client, f"/c/{home.token('contact')}", answer="cannot_answer", episode=home.state().episode)
    link, name, button = f"/f/{home.token('daniel')}", "07-utilities-and-house.md", BUTTONS[0]
    ways = {"": "First things to do", f"?document={name}": "Main water shut-off", f"?question={button['id']}": button["answer"]}
    for way, content in ways.items():
        assert content in unescape(home.client.get(link + way).text), way
    assert home.client.get(f"{link}?document=../../eval/questions.json").status_code == 404
    assert home.client.get(f"{link}?question=anything").status_code == 404
    home.outside.works = False
    for way, content in ways.items():
        blocked = home.client.get(link + way)
        assert blocked.status_code == 503 and content not in unescape(blocked.text), way
        assert '<meta http-equiv="refresh" content="15">' in blocked.text and blocked.headers["retry-after"] == "15"
    # Without the connection at all, the same.
    alone = TestClient(create_app(home.settings, clock=home.clock), follow_redirects=False)
    for way, content in ways.items():
        blocked = alone.get(link + way)
        assert blocked.status_code == 503 and content not in unescape(blocked.text), way
    home.outside.works = True
    press(home.client, f"/o/{home.token('owner')}")
    assert {home.client.get(link + way).status_code for way in ways} == {404}


@pytest.mark.parametrize("closed_meanwhile", [True, False])
def test_a_restored_disk_that_does_not_fit_shows_nothing_even_if_both_sides_say_open(anchored, closed_meanwhile):
    home = anchored
    home.pass_days(24)
    press(home.client, f"/c/{home.token('contact')}", answer="cannot_answer", episode=home.state().episode)
    link, copy = f"/f/{home.token('daniel')}", disk(home)
    # Rows are added while it stays open: a tick delivers the letters.
    home.pass_days(1 / 24)
    press(home.client, f"/c/{home.token('contact')}", answer="is_fine", episode="an-old-one")
    assert home.engine.catch_up("winters") == "same"
    if closed_meanwhile:  # and nothing outside knows of it
        home.outside.works = False
        press(home.client, f"/o/{home.token('owner')}")
        assert home.client.get(link).status_code == 404
        home.outside.works = True
    go_back(home, copy)
    assert home.state().phase is Phase.RELEASED and home.outside.read("winters").phase == "RELEASED"
    refused = home.client.get(link)
    assert refused.status_code == 404 and "First things to do" not in refused.text
    assert home.state().phase is Phase.ACTIVE and home.engine.catch_up("winters") == "same"
    with home.engine.store.reading() as db:
        assert ledger.entries(db, "winters")[-1].kind == anchor.HELD


def test_a_tick_waits_for_a_connection_that_is_still_waking_up(anchored, monkeypatch, capsys):
    home, slept = anchored, []
    works = home.outside.request

    def asleep_at_first(*args, **kwargs):
        if len(slept) < 40:  # 8 of the 30 seconds, more than the 6 of a call with the database locked
            raise GatewayError("pinecone", "HTTP 502", 502)
        return works(*args, **kwargs)

    monkeypatch.setattr(home.outside, "request", asleep_at_first)
    monkeypatch.setattr(home.outside, "_sleep", slept.append)
    monkeypatch.setattr(home.outside, "_clock", lambda: sum(slept))
    home.clock.advance(timedelta(hours=1))
    manage.tick(home.engine, {"inbox": Inbox(home.engine)})
    assert len(slept) == 40 and "anchor same" in capsys.readouterr().out


def test_opening_a_private_link_wakes_the_connection_and_the_public_pages_do_not(anchored, monkeypatch):
    woken = threading.Semaphore(0)
    monkeypatch.setattr(anchored.outside, "wake_up", lambda household: woken.release())
    for who, letter in ("owner", "o"), ("contact", "c"):
        assert anchored.client.get(f"/{letter}/{anchored.token(who)}").status_code == 200
        assert woken.acquire(timeout=60)
    for path in ("/", "/demo", "/healthz", "/o/a-guess"):
        anchored.client.get(path)
    assert not woken.acquire(timeout=0.3)


def test_the_first_page_says_what_the_last_wake_up_did(tmp_path):
    home = Home(tmp_path)
    assert "It last checked" not in home.client.get("/").text
    record = RecordFile(tmp_path)
    manage.tick(home.engine, {"inbox": Inbox(home.engine)}, record=record)
    page = home.client.get("/").text
    checked = re.search(r'It last checked at <time datetime="([^"]+)">(.*?)</time> on (.*?), and checks again at <time[^>]*>(.*?)</time>', page)
    assert checked.groups() == (T0.isoformat(), "09:00 UTC", "January 4", "10:00 UTC")
    assert "Its ledger has 2 rows, and no copy outside this computer" in page and "a day it also" not in page
    record.update(run=record.read().run | {"anchor": "same"},
                  recheck={"date": "2027-01-04", "answers": {"water": {"result": "same quote"}, "funeral": {"result": "call failed"}}})
    page = home.client.get("/").text
    assert "outside this computer says the same" in page and "1 the same as recorded, 1 not checked" in page
    record.update(run=record.read().run | {"anchor": "not connected"})
    assert "the connection to the copy outside this computer is missing" in home.client.get("/").text
    private = [home.token(who) for who in ("owner", "contact")] + ["winters", "Pinecone", "icm-vault"]
    assert not [p for p in private if p in page]


def test_a_recheck_adds_one_line_and_leaves_the_answer_alone(real_binder, tmp_path):
    client = real_binder
    open_binder(client)
    ask = lambda id: client.get("/demo/binder", params={"question": id}).text
    before = {b["id"]: ask(b["id"]) for b in BUTTONS}
    assert not any('id="rechecked"' in page for page in before.values())
    results = {"water": "same quote", "funeral": "another quote", "funeral-home": "refused again", "late-fee": "call failed"}
    RecordFile(tmp_path).update(recheck={"date": "2027-01-04", "answers": {k: {"result": v} for k, v in results.items()}})
    lines = {}
    for id, page in before.items():
        found = re.search(r'\n *<p class="note" id="rechecked">(.*?)</p>', now := ask(id))
        lines[id] = found.group(1)
        same_spaces = lambda text: re.sub(r"\s+", " ", text)
        assert same_spaces(now.replace(found.group(0), "")) == same_spaces(before[id])
    assert lines["water"] == "January 4: asked again, the model chose the same quote."
    assert "another quote. You see the recorded answer" in lines["funeral"]
    assert "again found no answer" in lines["funeral-home"]
    assert lines["late-fee"] == lines["passwords"] == "January 4: this question could not be asked again."


# --- The try-it page: preset questions, separate sessions, 30 minutes ---


def open_binder(client):
    press(client, "/demo/skip", days=24)
    press(client, "/demo/act", action="confirm", episode=hidden(client.get("/demo"), "episode"))


@pytest.fixture
def real_binder(tmp_path):
    """The try-it page with the fictional binder that it ships with."""
    return Home(tmp_path).client


def test_each_button_shows_the_prepared_answer_and_quote_letter_by_letter(real_binder):
    client = real_binder
    assert client.get("/demo/binder", params={"question": "water"}).status_code == 403
    open_binder(client)
    page = client.get("/demo/binder").text
    assert re.findall(r'name="question" value="([^"]*)"', page) == [b["id"] for b in BUTTONS]
    assert "<textarea" not in page and 'type="text"' not in page
    for button in BUTTONS:
        page = client.get("/demo/binder", params={"question": button["id"]}).text
        shown = lambda pattern: [unescape(x) for x in re.findall(pattern, page, re.S)]
        assert shown(r'aria-current="true">(.*?)</button>') == shown(r"<h3>(.*?)</h3>") == [button["question"]]
        assert shown(r'<p class="answer">(.*?)</p>') == [button["answer"]]
        quotes = re.findall(r'<div class="quote">(.*?)</div>', page, re.S)
        assert quotes == [str(draw(c["quote"])) for c in button["citations"]]
        assert [letters(q) for q in quotes] == [letters(c["quote"], drawn=False) for c in button["citations"]]
        assert shown(r'From <a href="(.*?)"') == [
            f"/demo/binder?document={c['document']}&question={button['id']}#quote" for c in button["citations"]]
        assert ('data-verdict="refused"' in page) == (not button["citations"]) and button["written_by"] in page
    for words in ("Where is the will?", "q23", ""):
        assert client.get("/demo/binder", params={"question": words}).status_code == 404


def letters(text, drawn=True):
    """The words of a page or of a document, without tags, Markdown signs and line breaks."""
    text = unescape(re.sub(r"<[^>]+>", " ", text)) if drawn else re.sub(r"^- |\*\*", " ", text)
    return re.sub(r"\s+", " ", re.sub(r"\s+(?=[.,:])", "", text)).strip()


def test_a_source_opens_the_paper_with_exactly_the_quote_marked(real_binder):
    client = real_binder
    open_binder(client)
    for button in BUTTONS:
        page = client.get("/demo/binder", params={"question": button["id"]}).text
        for link, citation in zip(re.findall(r'class="button plain" href="(.*?)"', page), button["citations"], strict=True):
            paper = client.get(unescape(link)).text.split('id="paper"')[1]
            assert paper.count('id="quote"') == 1
            marked = " ".join(re.findall(r"<mark[^>]*>(.*?)</mark>", paper, re.S))
            assert letters(marked) == letters(citation["quote"], drawn=False)


def test_pressing_the_buttons_calls_no_model_and_no_search(tmp_path, monkeypatch):
    calls = []

    def refuse(self, request, **_):
        calls.append(str(request.url))
        raise httpx.ConnectError("no calls from the web service", request=request)

    # Even with both connections in the environment, nothing may go out.
    monkeypatch.setenv("ICM_GATEWAY_URL_TEMPLATE", "http://gateway.example/{provider}/{connection_id}/{path}")
    monkeypatch.setenv("ICM_CONNECTION_PINECONE", "example-a")
    monkeypatch.setenv("ICM_CONNECTION_OPENROUTER", "example-b")
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)
    monkeypatch.setattr(HttpGateway, "request", lambda self, *a, **_: calls.append(a))
    monkeypatch.setattr(WordSearch, "search", lambda self, *a, **_: calls.append(a))
    monkeypatch.setattr(PineconeSearch, "search", lambda self, *a, **_: calls.append(a))
    monkeypatch.setattr(FreeModel, "ask", lambda self, *a, **_: calls.append(a))
    client = Home(tmp_path).client
    open_binder(client)
    for button in BUTTONS:
        assert client.get("/demo/binder", params={"question": button["id"]}).status_code == 200
    for form in ("checkpoint", {"action": "save"}), ("act", {"action": "check_in"}), ("checkpoint", {"action": "restore"}), ("show", {}), ("restart", {}):
        assert press(client, f"/demo/{form[0]}", **form[1]).status_code == 303
    assert calls == []
    with pytest.raises(httpx.ConnectError):  # the trap does catch a call
        httpx.get("http://gateway.example/")
    assert calls


def test_a_button_whose_quote_is_not_in_the_named_document_is_not_offered(tmp_path):
    chunks = [c for d in LocalFolder(ROOT / "demo" / "binder").documents() for c in split(d)]
    changed = json.loads(json.dumps(BUTTONS))
    changed[0]["citations"][0]["quote"] = "The benefit is $1,000,000."
    changed[1]["citations"][0]["document"] = "03-life-insurance-summary.md"
    changed[2]["citations"] = []
    file = tmp_path / "answers.json"
    file.write_text(json.dumps(changed), encoding="utf-8")
    assert list(Desk(file, chunks).questions) == [b["id"] for b in BUTTONS[3:]]


def test_another_visitor_cannot_answer_for_this_family(home):
    mine, other = home.client, TestClient(home.client.app, follow_redirects=False)
    press(mine, "/demo/skip", days=24)
    episode = hidden(mine.get("/demo"), "episode")
    press(other, "/demo/act", action="confirm", episode=episode)
    press(other, "/demo/act", action="check_in")
    assert phase(mine) == "AWAITING_CONFIRMATION"
    for forged in ("", "x" * 32):
        stranger = TestClient(home.client.app, cookies={"icm_demo": forged}, follow_redirects=False)
        assert press(stranger, "/demo/act", action="check_in").status_code == 409
    assert phase(mine) == "AWAITING_CONFIRMATION" and home.state().phase is Phase.ACTIVE


def test_a_session_is_deleted_after_30_minutes_without_use(tmp_path):
    path, real = tmp_path / "demo.sqlite", SimulatedClock(T0)
    Store(path, disposable=True, create=True).close()
    demo = DemoSessions(path, real)
    old = demo.create()
    real.advance(timedelta(minutes=29))
    assert demo.exists(old)
    demo.skip(old, timedelta(days=21), "request-1")  # using it starts the 30 minutes again
    real.advance(timedelta(minutes=29))
    assert demo.exists(old)
    real.advance(timedelta(minutes=1))
    assert not demo.exists(old)
    new = demo.create()
    with demo.store.reading() as db:
        for table in ("ledger", "outbox", "tokens", "requests", "inbox"):
            owners = {h for (h,) in db.execute(f"SELECT DISTINCT household_id FROM {table}")}
            assert old not in owners, table
        assert db.execute("SELECT id FROM households").fetchall() == [(new,)]
    demo.store.close()


@pytest.fixture
def three_at_most(tmp_path, monkeypatch):
    monkeypatch.setattr("demo.sessions.MAX_SESSIONS", 3)
    path, real = tmp_path / "demo.sqlite", SimulatedClock(T0)
    Store(path, disposable=True, create=True).close()
    demo = DemoSessions(path, real)
    yield demo, real
    demo.store.close()


def test_the_number_of_sessions_is_limited_and_the_least_used_goes_first(three_at_most):
    demo, real = three_at_most
    sessions = []
    for _ in range(3):
        sessions.append(demo.create())
        real.advance(timedelta(minutes=1))
    real.advance(timedelta(minutes=3))  # used 6, 5 and 4 minutes ago
    demo.skip(sessions[0], timedelta(days=1), "request-1")  # the oldest, but just used
    newest = demo.create()
    assert [demo.exists(s) for s in (*sessions, newest)] == [True, False, True, True]


def test_nobody_loses_a_session_in_use_to_a_new_visitor(three_at_most):
    demo, real = three_at_most
    sessions = [demo.create() for _ in range(3)]
    real.advance(timedelta(minutes=4, seconds=59))
    for _ in range(5):
        with pytest.raises(NoRoom):
            demo.create()
    assert all(map(demo.exists, sessions))
    demo.forget_old_sessions()  # the hourly run takes only those of 30 minutes
    assert all(map(demo.exists, sessions))
    real.advance(timedelta(seconds=1))
    assert demo.exists(demo.create()) and [demo.exists(s) for s in sessions].count(False) == 1


def copies(home):
    with closing(sqlite3.connect(home.settings.demo_database)) as db:
        return db.execute("SELECT count(*) FROM demo_sessions").fetchone()[0]


def test_looking_at_the_page_makes_no_copy_and_the_first_press_does(home):
    app = home.client.app
    pages = [TestClient(app).get("/demo") for _ in range(20)]
    assert copies(home) == 0 and not any(p.cookies for p in pages)
    assert all(p.status_code == 200 and 'data-phase="ACTIVE"' in p.text for p in pages)
    for path, form in [("/demo/skip", {"days": 21}), ("/demo/act", {"action": "check_in"}),
                       ("/demo/checkpoint", {"action": "save"}), ("/demo/show", {})]:
        before, new = copies(home), TestClient(app, follow_redirects=False)
        reply = press(new, path, **form)
        assert reply.status_code == 303 and new.cookies["icm_demo"] and copies(home) == before + 1
    assert press(new, "/demo/act", action="check_in").status_code == 303 and copies(home) == before + 1


def test_when_every_copy_is_in_use_a_new_visitor_is_told_so(home, monkeypatch):
    monkeypatch.setattr("demo.sessions.MAX_SESSIONS", 2)
    mine = home.client
    press(mine, "/demo/skip", days=21)
    replies = [press(TestClient(mine.app, follow_redirects=False), "/demo/act", action="check_in") for _ in range(6)]
    assert [r.status_code for r in replies] == [303] + [503] * 5 and copies(home) == 2
    assert "have been used in the last 5 minutes" in replies[-1].text and replies[-1].headers["retry-after"] == "300"
    assert TestClient(mine.app).get("/demo").status_code == 200  # looking is still possible
    assert press(mine, "/demo/skip", days=3).status_code == 303 and phase(mine) == "AWAITING_CONFIRMATION"


def test_a_copy_that_is_gone_says_why(home):
    press(home.client, "/demo/skip", days=7)
    with closing(sqlite3.connect(home.settings.demo_database)) as db, db:
        db.execute("DELETE FROM demo_sessions")
    gone = press(home.client, "/demo/skip", days=7)
    assert gone.status_code == 409 and "30 minutes without use" in gone.text and "makes room for the next" in gone.text
    assert phase(home.client) == "ACTIVE" and not home.client.cookies and copies(home) == 0


def test_the_story_ends_after_two_years(home):
    client = home.client
    while (reply := press(client, "/demo/skip", days=21)).status_code == 303:
        pass
    assert len(kept(home, client)["requests"]) == 730 // 21  # far from the limit on presses
    assert reply.status_code == 409 and "ends after two years" in reply.text and 'action="/demo/restart"' in reply.text
    day = lambda: int(re.search(r"day (\d+)<", client.get("/demo").text)[1])
    assert day() == 730 // 21 * 21
    assert press(client, "/demo/skip", days=3).status_code == 303  # up to the day itself
    assert press(client, "/demo/act", action="check_in").status_code == 303
    client.post("/demo/restart")
    assert day() == 0


def kept(home, client):
    """Everything that a press could change in this visitor's copy, as the database has it."""
    mine = (client.cookies["icm_demo"],)
    with closing(sqlite3.connect(home.settings.demo_database)) as db:
        return {
            table: db.execute(f"SELECT * FROM {table} WHERE {key} = ? ORDER BY rowid", mine).fetchall()
            for table, key in [("ledger", "household_id"), ("requests", "household_id"), ("outbox", "household_id"),
                               ("demo_sessions", "id"), ("demo_checkpoints", "id"), ("demo_outside", "id")]
        }


def pressed_before(home, client, times):
    """As if this visitor had pressed so often already."""
    with closing(sqlite3.connect(home.settings.demo_database)) as db, db:
        db.executemany("INSERT INTO requests VALUES (?, ?)",
                       [(client.cookies["icm_demo"], f"earlier-{n}") for n in range(times)])


EVERY_PRESS = [("/demo/skip", {"days": 1}), ("/demo/act", {"action": "check_in"}),
               ("/demo/checkpoint", {"action": "save"}), ("/demo/checkpoint", {"action": "restore"})]


def test_one_copy_takes_300_presses_and_no_more(home):
    client = home.client
    press(client, "/demo/checkpoint", action="save")
    pressed_before(home, client, 298)
    assert press(client, "/demo/act", action="check_in").status_code == 303
    before = kept(home, client)
    assert len(before["requests"]) == 300
    for path, form in EVERY_PRESS:
        reply = press(client, path, **form)
        assert reply.status_code == 429 and "That did not work" in reply.text and "Nothing has changed" in reply.text
        assert kept(home, client) == before
    assert client.get("/demo").status_code == 200  # looking is still possible
    client.post("/demo/restart")
    assert press(client, "/demo/act", action="check_in").status_code == 303  # and so is a new copy


def test_saving_and_restoring_does_not_get_around_the_limit(home):
    client = home.client
    press(client, "/demo/act", action="check_in")
    pressed_before(home, client, 270)
    most, replies = 0, []
    for _ in range(20):
        for path, form in EVERY_PRESS[1:]:
            replies.append(press(client, path, **form).status_code)
            most = max(most, len(kept(home, client)["requests"]))
    assert most == 300 and set(replies) == {303, 429} and replies[-1] == 429


@pytest.mark.parametrize("path, form", [("/demo", None), ("/demo/binder", None), *EVERY_PRESS])
def test_a_copy_that_goes_while_its_visitor_presses_says_why_too(home, monkeypatch, path, form):
    """The hourly run or a new visitor can delete it after the page has looked for it."""
    client, demo = home.client, home.demo
    press(client, "/demo/skip", days=7)
    looked = demo.exists

    def goes_right_after(session_id):
        found = looked(session_id)
        with demo.store.transaction() as db:
            _delete(db, session_id)
        return found

    monkeypatch.setattr(demo, "exists", goes_right_after)
    reply = client.get(path) if form is None else press(client, path, **form)
    assert reply.status_code == 409 and "This copy of the story is gone" in reply.text


def test_reading_the_binder_is_using_the_copy(three_at_most):
    demo, real = three_at_most
    reader = demo.create()
    demo.skip(reader, timedelta(days=21), "request-1")
    demo.skip(reader, timedelta(days=3), "request-2")
    demo.send(reader, ContactConfirm(demo.view(reader).state.episode), "request-3")
    others = [demo.create() for _ in range(2)]
    real.advance(timedelta(minutes=6))
    told = demo.view(reader).now
    assert demo.may_read(reader)
    newest = demo.create()  # there is no room, and somebody has to go
    assert [demo.exists(s) for s in (reader, *others, newest)].count(False) == 1 and demo.exists(reader)
    for _ in range(3):  # and for longer than the 30 minutes
        real.advance(timedelta(minutes=20))
        assert demo.exists(reader) and demo.may_read(reader)
    assert demo.view(reader).now == told  # reading does not move the story


def test_a_visitor_who_waits_too_long_is_sent_away_and_nothing_changes(home, monkeypatch):
    monkeypatch.setattr("demo.sessions.WAIT_SECONDS", 0.05)
    client = home.client
    press(client, "/demo/skip", days=7)
    demo = home.demo
    with demo._one_at_a_time():
        replies = [press(client, "/demo/skip", days=7), client.get("/demo"), client.get("/demo/binder")]
        assert client.get("/healthz").status_code == 200
    for reply in replies:
        assert reply.status_code == 503 and "nothing has changed" in reply.text and reply.headers["retry-after"] == "5"
    assert "day 7<" in client.get("/demo").text


def test_only_some_may_wait_at_a_time(home, monkeypatch):
    """So that visitors of this page never take all the threads that answer requests."""
    demo = home.demo
    monkeypatch.setattr("demo.sessions.WAIT_SECONDS", 20)
    assert MAX_WAITING <= 20
    done = []

    def wait():
        with demo._one_at_a_time():
            done.append(1)

    with demo._one_at_a_time():
        others = [threading.Thread(target=wait) for _ in range(MAX_WAITING - 1)]
        for other in others:
            other.start()
        while demo._waiting._value:
            pass
        with pytest.raises(Busy), demo._one_at_a_time():
            pass
    for other in others:
        other.join(20)
    assert len(done) == MAX_WAITING - 1


def test_the_end_of_a_long_ledger_is_found_without_walking_through_it(home):
    with home.engine.store.reading() as db:
        steps = []
        db.set_trace_callback(steps.append)
        anchor.epoch_of(db, "winters")
        db.set_trace_callback(None)
        plan = " ".join(row[3] for row in db.execute("EXPLAIN QUERY PLAN " + steps[0]))
        assert plan.count("USING COVERING INDEX ledger_by_kind (household_id=? AND kind=?)") == 3
        db.execute("DROP INDEX ledger_by_kind")
    with closing(Store(home.settings.database)) as store, store.reading() as db:  # a file made before there was one
        assert db.execute("SELECT 1 FROM sqlite_master WHERE name = 'ledger_by_kind'").fetchone()
