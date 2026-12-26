import json
import re
from datetime import datetime, timedelta, timezone
from itertools import count
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import manage
from app.main import create_app
from app.settings import Settings
from binder.documents import split
from binder.methods import CHOSEN, version
from binder.sources import LocalFolder
from core.clock import SimulatedClock
from core.engine import Engine
from core.machine import ContactConfirm, Phase
from core.outbox import Dispatcher, Inbox
from core.replay import Replay
from core.store import Store
from demo.questions import QUESTIONS
from demo.sessions import DemoSessions

T0 = datetime(2027, 1, 4, 9, tzinfo=timezone.utc)
FRESH = (f"request-{n}" for n in count())


def press(client, url, **data):
    """Send a form that was opened just now."""
    return client.post(url, data={"request_id": next(FRESH)} | data)


def hidden(page, name):
    return re.search(rf'name="{name}" value="([^"]*)"', page.text).group(1)


EXAMPLE = Path(__file__).parent.parent / "ops" / "household.example.json"


class Home:
    def __init__(self, tmp_path):
        self.settings = Settings(data_dir=tmp_path)
        self.clock = SimulatedClock(T0)
        Store(self.settings.demo_database, disposable=True, create=True).close()
        self.engine = Engine(Store(self.settings.database, create=True), self.clock)
        example = tmp_path / "synthetic.json"
        example.write_text(json.dumps({
            "household_id": "winters", "owner_name": "Example", "contact_name": "Other",
            "family": {"daniel": "Sample"},
        }), encoding="utf-8")
        manage.init(self.engine, example)
        self.client = TestClient(create_app(self.settings, clock=self.clock), follow_redirects=False)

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


def test_healthz(home):
    assert home.client.get("/healthz").json() == {"ok": True}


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
    assert press(client, "/demo/skip", days=7).status_code == 409
    client.get("/demo")
    for days in ("0", "-1", "61", "x"):
        assert press(client, "/demo/skip", days=days).status_code == 422
    assert press(client, "/demo/act", action="release").status_code == 422
    assert client.get("/demo/skip").status_code == 405
    press(client, "/demo/skip", days=60)
    client.post("/demo/restart")
    assert phase(client) == "ACTIVE"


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
    assert len(ids) == len(set(ids)) == 4 + 4 + 1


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


# --- The try-it page: preset questions, separate sessions, 30 minutes ---


def open_binder(client):
    client.get("/demo")
    press(client, "/demo/skip", days=24)
    press(client, "/demo/act", action="confirm", episode=hidden(client.get("/demo"), "episode"))


@pytest.fixture
def real_binder(tmp_path):
    """The try-it page with the fictional binder that it ships with."""
    return Home(tmp_path).client


def test_preset_questions_are_answered_with_a_quote_or_refused(real_binder):
    client = real_binder
    assert client.get("/demo/binder", params={"question": "will"}).status_code == 409
    open_binder(client)
    page = client.get("/demo/binder").text
    assert page.count('name="question"') == 6 and "<textarea" not in page and 'type="text"' not in page
    answered = client.get("/demo/binder", params={"question": "will"}).text
    assert 'data-verdict="answered"' in answered and "vault at Alden &amp; Frost" in answered
    assert "/demo/binder?document=09-will-and-legal-papers.md" in answered and "word match" in answered
    refused = client.get("/demo/binder", params={"question": "passcode"}).text
    assert 'data-verdict="refused"' in refused and "I could not find that in the binder." in refused
    for words in ("Where is the will?", "dev-03", ""):
        assert client.get("/demo/binder", params={"question": words}).status_code == 404


def test_an_answer_written_by_a_model_says_so_and_shows_its_quote(tmp_path):
    chunks = [c for d in LocalFolder(EXAMPLE.parent.parent / "demo" / "binder").documents() for c in split(d)]
    chunk = next(c for c in chunks if "original signed will" in c.text)
    citation = {"chunk_id": chunk.id, "document": chunk.document, "title": chunk.title, "quote": "The **original signed will** is in the vault"}
    kept = {QUESTIONS["will"]: {"text": "Ask the <lawyer>.", "citations": [citation], "verdict": "answered"},
            QUESTIONS["fund"]: {"text": "", "citations": [], "verdict": "refused"}}
    (tmp_path / "answers.json").write_text(json.dumps({"version": version(CHOSEN, chunks), "answers": kept}))
    client = Home(tmp_path).client
    open_binder(client)
    page = client.get("/demo/binder", params={"question": "will"}).text
    assert "Ask the &lt;lawyer&gt;." in page and "The original signed will is in the vault" in page
    assert CHOSEN.with_model in page and "found word for word" in page and "Extractive" not in page
    page = client.get("/demo/binder", params={"question": "fund"}).text
    assert 'data-verdict="refused"' in page and CHOSEN.with_model in page and "word for word" not in page
    assert "not written by a model" in client.get("/demo/binder", params={"question": "keys"}).text


def test_another_visitor_cannot_answer_for_this_family(home):
    mine, other = home.client, TestClient(home.client.app, follow_redirects=False)
    mine.get("/demo"), other.get("/demo")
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
    demo.skip(old, timedelta(days=24), "request-1")  # using it starts the 30 minutes again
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


def test_the_number_of_sessions_is_limited_and_the_least_used_goes_first(tmp_path, monkeypatch):
    monkeypatch.setattr("demo.sessions.MAX_SESSIONS", 3)
    path, real = tmp_path / "demo.sqlite", SimulatedClock(T0)
    Store(path, disposable=True, create=True).close()
    demo = DemoSessions(path, real)
    sessions = []
    for _ in range(3):
        sessions.append(demo.create())
        real.advance(timedelta(minutes=1))
    demo.skip(sessions[0], timedelta(days=1), "request-1")  # the oldest, but just used
    real.advance(timedelta(minutes=1))
    newest = demo.create()
    assert [demo.exists(s) for s in (*sessions, newest)] == [True, False, True, True]
    demo.store.close()
