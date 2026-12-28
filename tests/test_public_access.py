"""What someone who only knows the public address can see and do."""

import io
import logging
import re
from contextlib import closing
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.settings import Settings
from core.clock import SimulatedClock, SystemClock
from core.engine import Engine
from core.machine import ContactConfirm, Phase
from core.outbox import Dispatcher, Inbox
from core.replay import Replay
from core.store import Store
from ops.prepare_synthetic import prepare


@pytest.fixture
def released(tmp_path, monkeypatch):
    """A real household whose binder is open, so that every kind of link exists."""
    monkeypatch.setenv("ICM_DATA_DIR", str(tmp_path.resolve() / "icm-data"))
    monkeypatch.setenv("ICM_BASE_URL", "https://example.invalid")
    prepare()
    settings = Settings.from_env()
    clock = SimulatedClock(SystemClock().now())
    with closing(Store(settings.database)) as store:
        engine = Engine(store, clock)
        deliver = lambda: Dispatcher(engine, {"inbox": Inbox(engine)}).run_once("winters")
        deliver()
        Replay(engine, "winters").tick_until(clock.now() + timedelta(days=25), deliver)
        state, _ = engine.handle("winters", ContactConfirm(engine.load("winters")[1].episode))
        assert state.phase is Phase.RELEASED
    return settings, create_app(settings, clock=clock)


def tokens(path, disposable):
    with closing(Store(path, disposable=disposable)) as store, store.reading() as db:
        return [t for (t,) in db.execute("SELECT token FROM tokens")]


def walk_through_the_demo(client):
    """Presses everything a visitor can press. Returns all replies."""
    seen = [client.get(p) for p in ("/", "/proof", "/healthz", "/demo", "/static/style.css", "/static/countdown.js", "/static/binder.svg")]

    def press(path, **data):
        page = client.get("/demo").text
        form = {name: re.search(rf'name="{name}" value="([^"]*)"', page).group(1) for name in ("request_id", "episode")}
        seen.extend([client.post(path, data=form | data), client.get("/demo")])

    press("/demo/act", action="check_in")
    press("/demo/skip", days=21)
    press("/demo/act", action="deny")
    press("/demo/skip", days=21)
    press("/demo/act", action="confirm")
    press("/demo/checkpoint", action="save")
    press("/demo/act", action="check_in")
    press("/demo/checkpoint", action="restore")
    seen.append(client.get("/demo/binder"))
    assert seen[-1].status_code == 403 and "Daniel gets no papers" in seen[-1].text
    seen += [client.post("/demo/show"), client.get("/demo")]
    press("/demo/act", action="confirm")
    press("/demo/skip", days=21)
    press("/demo/skip", days=3)
    press("/demo/act", action="confirm")
    page = client.get("/demo/binder")
    assert page.status_code == 200
    seen.append(page)
    seen += [client.get("/demo/binder", params={"question": q}) for q in re.findall(r'name="question" value="(\w+)"', page.text)]
    seen += [client.get(link) for link in re.findall(r'href="(/demo/binder\?document=[^"]+)"', page.text)]
    return seen


def test_no_private_link_shows_up_on_public_pages_in_headers_or_in_the_log(released):
    settings, app = released
    log = io.StringIO()
    handler = logging.StreamHandler(log)
    logging.getLogger().addHandler(handler)
    logging.getLogger().setLevel(logging.DEBUG)
    try:
        with TestClient(app, base_url="https://example.invalid", follow_redirects=False) as client:
            seen = walk_through_the_demo(client)
            pages = [client.get(p, headers={"x": "y"}) for p in ("/o/guess", "/c/guess", "/i/guess", "/f/guess", "/nothing")]
            assert {r.status_code for r in pages} == {404}
            seen += pages
            assert client.post("/demo/act", data={"action": "send", "request_id": "12345678"}).status_code == 422
    finally:
        logging.getLogger().removeHandler(handler)
        logging.getLogger().setLevel(logging.WARNING)
    private = tokens(settings.database, False) + tokens(settings.demo_database, True)
    assert len(private) >= 8
    shown = "\n".join(f"{r.headers}\n{r.text}" for r in seen) + log.getvalue()
    assert not [t for t in private if t in shown]


def test_visitors_have_no_way_to_type_upload_or_send(released):
    _, app = released
    with TestClient(app, base_url="https://example.invalid", follow_redirects=False) as client:
        pages = "".join(r.text for r in walk_through_the_demo(client) if "html" in r.headers.get("content-type", ""))
    assert set(re.findall(r'<input type="(\w+)"', pages)) == {"hidden"} and len(re.findall(r"<input", pages)) == len(
        re.findall(r'<input type="hidden"', pages))
    assert not re.search(r"<textarea|<select|contenteditable|multipart|type=.file", pages)
    assert set(re.findall(r'<form method="post" action="([^"]+)"', pages)) == {
        "/demo/skip", "/demo/act", "/demo/restart", "/demo/checkpoint", "/demo/show"}


def test_there_are_no_other_addresses(released):
    """An operator works with `app.manage` inside the Sprite. Nothing of that is on the web."""
    _, app = released
    known = {(m, r.path) for r in app.routes for m in (getattr(r, "methods", None) or {"MOUNT"})}
    assert known - {("HEAD", p) for _, p in known} == {
        ("GET", "/"), ("GET", "/proof"), ("GET", "/healthz"), ("MOUNT", "/static"),
        ("GET", "/demo"), ("POST", "/demo/skip"), ("POST", "/demo/act"), ("POST", "/demo/restart"), ("GET", "/demo/binder"),
        ("POST", "/demo/checkpoint"), ("POST", "/demo/show"),
        ("GET", "/o/{token}"), ("POST", "/o/{token}"), ("GET", "/c/{token}"), ("POST", "/c/{token}"),
        ("GET", "/i/{token}"), ("GET", "/f/{token}"),
    }
    with TestClient(app) as client:
        for path in ("/docs", "/openapi.json", "/manage", "/tick", "/status", "/links", "/init", "/static/../main.py",
                     "/static/%2e%2e/main.py", "/icm.sqlite"):
            assert client.get(path).status_code == 404, path


def test_visitors_do_not_share_anything(released):
    _, app = released
    new = lambda: TestClient(app, base_url="https://example.invalid", follow_redirects=False)
    with new() as one:
        two = new()
        for client in (one, two):
            client.get("/demo")
            assert not client.cookies  # looking at the page makes no copy
            client.post("/demo/checkpoint", data={"action": "save", "request_id": "one-press"})
        ids = {c.cookies["icm_demo"] for c in (one, two)}
        assert len(ids) == 2
        form = re.search(r'name="request_id" value="([^"]+)"', one.get("/demo").text).group(1)
        one.post("/demo/skip", data={"days": 21, "request_id": form})
        phase = lambda c: re.search(r'data-phase="(\w+)"', c.get("/demo").text).group(1)
        assert (phase(one), phase(two)) == ("ALERTING", "ACTIVE")
        gone = new()
        gone.cookies.set("icm_demo", "a-copy-that-was-deleted", path="/demo")
        assert gone.post("/demo/skip", data={"days": 21, "request_id": form}).status_code == 409


def test_a_request_far_larger_than_any_form_is_refused_before_it_is_read(released):
    _, app = released
    sent = []

    def pieces(most):
        for _ in range(most):
            sent.append(1)
            yield b"x" * 8192

    with TestClient(app, base_url="https://example.invalid", follow_redirects=False) as client:
        form = {"action": "check_in", "request_id": "12345678"}
        assert client.post("/demo/act", data=form, files={"file": b"x" * 70_000}).status_code == 413
        assert client.post("/o/guess", content=b"x" * 65_537).status_code == 413
        kind = {"Content-Type": "application/x-www-form-urlencoded"}
        assert client.post("/demo/act", content=pieces(20), headers=kind).status_code == 413
        assert "content-security-policy" in client.post("/demo/act", content=b"x" * 65_537).headers
        assert client.post("/demo/act", data=form | {"episode": "x" * 60_000}).status_code == 303


def test_a_body_that_is_too_long_is_never_received():
    import asyncio

    from app.limits import MOST_BYTES, BodyLimit

    async def ask(headers, pieces):
        received, answer = [], []

        async def receive():
            received.append(1)
            return {"type": "http.request", "body": b"x" * 8192, "more_body": len(received) < pieces}

        async def send(message):
            answer.append(message)

        async def app(scope, receive, send):
            while (await receive())["more_body"]:
                pass

        try:
            await BodyLimit(app)({"type": "http", "headers": headers}, receive, send)
        except Exception as error:
            return len(received), error.status_code
        return len(received), answer[0]["status"] if answer else 200

    assert asyncio.run(ask([(b"content-length", b"50000000")], 6000)) == (0, 413)
    assert asyncio.run(ask([], 6000)) == (MOST_BYTES // 8192 + 1, 413)
    assert asyncio.run(ask([], 8)) == (8, 200)
