import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import manage
from app.main import create_app
from app.settings import Settings
from core.clock import SimulatedClock
from core.engine import Engine
from core.machine import ContactConfirm, Phase
from core.outbox import Dispatcher, Inbox
from core.replay import Replay
from core.store import Store

T0 = datetime(2027, 1, 4, 9, tzinfo=timezone.utc)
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
    reply = home.client.post(url)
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
    assert home.client.post(url, data={"answer": "cannot_answer"}).status_code == 422
    assert home.state().phase is Phase.ACTIVE  # too early: recorded only
    home.pass_days(7, 7, 7, 3)
    assert "<button" in home.client.get(url).text
    assert home.client.post(url, data={"answer": "nonsense"}).status_code == 422
    page = home.client.get(url).text
    episode = re.search(r'name="episode" value="([^"]+)"', page).group(1)
    assert home.client.post(url, data={"answer": "cannot_answer", "episode": episode}).status_code == 303
    assert home.state().phase is Phase.RELEASED


def test_family_link_stops_working_when_the_owner_returns(home):
    home.pass_days(7, 7, 7, 3)
    home.engine.handle("winters", ContactConfirm(home.state().episode))
    url = f"/f/{home.token('daniel')}"
    assert home.client.get(url).status_code == 200
    home.client.post(f"/o/{home.token('owner')}")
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
    client.post("/demo/skip", data={"days": 21})
    assert phase(client) == "ALERTING"
    episode = re.search(r'name="episode" value="([^"]+)"', client.get("/demo").text).group(1)
    client.post("/demo/act", data={"action": "confirm", "episode": episode})
    assert phase(client) == "ALERTING"
    assert "grace period has not ended" in client.get("/demo").text
    client.post("/demo/skip", data={"days": 3})
    assert phase(client) == "AWAITING_CONFIRMATION"
    episode = re.search(r'name="episode" value="([^"]+)"', client.get("/demo").text).group(1)
    client.post("/demo/act", data={"action": "confirm", "episode": episode})
    assert phase(client) == "RELEASED"
    assert "family binder is open to you" in client.get("/demo").text
    page = client.get("/demo/binder", params={"document": "01-first-things-to-do.md"}).text
    assert "Call Ruth first" in page
    client.post("/demo/act", data={"action": "check_in"})
    assert phase(client) == "ACTIVE" and client.get("/demo/binder").status_code == 403


def test_demo_visitors_do_not_share_anything(home):
    other = TestClient(home.client.app, follow_redirects=False)
    assert phase(home.client) == phase(other) == "ACTIVE"
    home.client.post("/demo/skip", data={"days": 21})
    assert phase(home.client) == "ALERTING" and phase(other) == "ACTIVE"
    assert home.state().phase is Phase.ACTIVE  # and the real household is untouched


def test_demo_rejects_odd_input_and_ended_sessions(home):
    client = home.client
    assert client.post("/demo/skip", data={"days": 7}).status_code == 409
    client.get("/demo")
    for days in ("0", "-1", "61", "x"):
        assert client.post("/demo/skip", data={"days": days}).status_code == 422
    assert client.post("/demo/act", data={"action": "release"}).status_code == 422
    assert client.get("/demo/skip").status_code == 405
    client.post("/demo/skip", data={"days": 60})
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
    assert home.client.post(url, data=old).status_code == 303
    assert home.state().phase is Phase.ACTIVE and home.state().missed == 0 and not home.state().episode
    page = home.client.get(url)
    assert page.status_code == 200 and "<button" not in page.text
    home.pass_days(24)
    assert home.client.post(url, data=old).status_code == 303
    assert home.state().phase is Phase.AWAITING_CONFIRMATION
    assert home.token("daniel") is None
    assert home.client.post(url, data=old | {"episode": home.state().episode}).status_code == 303
    assert home.state().phase is Phase.RELEASED
