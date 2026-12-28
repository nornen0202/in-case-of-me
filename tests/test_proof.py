"""The public proof page: what it may say, and that its numbers are the recorded ones."""

import json
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import manage
from app.main import create_app
from app.proof import LETTERS, MEASURED, public_row, public_rows
from app.record import RecordFile
from app.settings import Settings
from core import anchor, ledger
from core.clock import SimulatedClock
from core.engine import Engine, Profile
from core.ledger import Entry
from core.machine import Config, ContactConfirm, Phase
from core.outbox import Dispatcher, Inbox
from core.replay import Replay
from core.store import Store
from gateway.client import GatewayError, HttpGateway

ROOT = Path(__file__).parent.parent
RESULTS = ROOT / "eval" / "results"
T0 = datetime(2026, 12, 26, 9, tzinfo=timezone.utc)


@pytest.fixture
def opened(tmp_path):
    """A household with telling names, whose binder is open."""
    settings, clock = Settings(data_dir=tmp_path), SimulatedClock(T0)
    Store(settings.demo_database, disposable=True, create=True).close()
    engine = Engine(Store(settings.database, create=True), clock)
    engine.enrol(Config(household_id="secret-house", family_ids=("secret-person",)),
                 Profile("Ownername", "Contactname", {"secret-person": "Membername"}, {"contact": "someone@example.invalid"}))
    deliver = lambda: Dispatcher(engine, {"inbox": Inbox(engine)}).run_once("secret-house")
    deliver()
    Replay(engine, "secret-house").tick_until(T0 + timedelta(days=25), deliver)
    state, _ = engine.handle("secret-house", ContactConfirm(engine.load("secret-house")[1].episode))
    assert state.phase is Phase.RELEASED
    manage.tick(engine, {"inbox": Inbox(engine)}, record=RecordFile(tmp_path))
    yield engine, TestClient(create_app(settings, clock=clock)), tmp_path
    engine.store.close()


def test_the_page_shows_the_ledger_without_anything_private(opened):
    engine, client, _ = opened
    page = client.get("/proof").text
    with engine.store.reading() as db:
        rows = ledger.entries(db, "secret-house")
        private = {t for (t,) in db.execute("SELECT token FROM tokens")}
        private |= {k for (k,) in db.execute("SELECT key FROM outbox")}
        private |= {b for (b,) in db.execute("SELECT id FROM households")}
    private |= {row.hash for row in rows} | {engine.load("secret-house")[1].episode}
    private |= {"Ownername", "Contactname", "Membername", "secret", "example.invalid", "Pinecone", "icm-vault", "namespace"}
    assert len(private) > 20 and all(private)
    assert not [p for p in private if p in page]
    assert re.findall(r'<span class="hash">.*?</span>(\w+)</span>', page) == [r.hash[:8] for r in rows[::-1]][:100]
    assert f"{len(rows)} rows, chain intact" in page and "ContactConfirm" in page


def test_a_row_of_an_unknown_kind_or_with_new_details_says_nothing_about_them():
    data = {"phase": "SECRET", "round": "secret", "missed": 2, "epoch": None, "note": "secret",
            "actions": [{"type": "Held", "reason": "secret"}, {"type": "Notify", "key": "secret"}, "secret"]}
    row = public_row(Entry(7, T0.isoformat(), "SecretKind", data, "0" * 64, "ab" * 32))
    assert "secret" not in repr(row).lower()
    assert (row.kind, row.phase, row.round, row.missed, row.reason, row.hash) == ("Other", None, None, 2, None, "abababab")


def test_a_row_says_exactly_which_letters_went_out(opened):
    engine, client, _ = opened
    with engine.store.reading() as db:
        entries = ledger.entries(db, "secret-house")
    words = [row.words for row in public_rows(entries) if row.kind == "Tick"]
    alerts = [w for w in words if "alert" in w]
    assert alerts[0] == "Sent alert 1 to the owner" and alerts[5] == "Sent alert 6 to the owner"
    assert words[0] == words[1] == "Sent the weekly question to the owner"
    assert [w for w in words if "contact" in w] == ["Sent alert 7 to the owner and asked the contact to confirm"]
    delivered = [row.words for row in public_rows(entries) if row.kind == "Delivered"]
    assert "Delivered: the question to the contact" in delivered and "Delivered: an alert to the owner" in delivered
    assert set(LETTERS) == {"owner_check_in", "owner_alert", "contact_confirm_request", "family_release", "false_alarm"}
    page = client.get("/proof").text
    assert "Sent alert 6 to the owner" in page and "or reminded" not in page


def test_reminders_are_counted_for_each_run_of_alerts():
    def tick(seq, episode, *templates):
        data = {"episode": episode, "actions": [{"type": "Notify", "template": t} for t in templates]}
        return Entry(seq, T0.isoformat(), "Tick", data, "", "0" * 64)
    ask = "contact_confirm_request"
    rows = public_rows([tick(1, "a", ask), tick(2, "a", ask), tick(3, "a", ask), tick(4, "b", ask), tick(5, "b", "secret")])
    assert [r.words for r in rows] == [
        "Asked the contact to confirm", "Reminded the contact, time 1", "Reminded the contact, time 2",
        "Asked the contact to confirm", "Looked at the time"]


def test_older_rows_are_folded_but_not_a_red_one(opened, monkeypatch):
    _, client, _ = opened
    page = client.get("/proof").text
    latest, older = page.split('<details class="older-rows">')
    count = lambda text: len(re.findall(r'id="row-\d+"', text))
    assert count(latest) == 6 and count(older) > 6 and f"<summary>{count(older)} earlier</summary>" in older
    monkeypatch.setattr("app.main.MOST_ROWS", 10)
    page = client.get("/proof").text
    last = int(re.findall(r'id="row-(\d+)"', page)[-1])
    assert count(page) == 10 and f"Rows 1 to {last - 1} are not listed here." in page


def test_a_changed_row_is_noticed_at_the_next_visit(opened):
    engine, client, _ = opened
    with engine.store.transaction() as db:
        db.execute("DROP TRIGGER IF EXISTS ledger_no_update")
        db.execute("UPDATE ledger SET at = '2026-12-26T10:00:00+00:00' WHERE seq = 3")
    assert "chain broken at row 3" in client.get("/proof").text


def test_the_restore_of_december_26_is_explained_and_another_one_is_not():
    held = {"phase": "ACTIVE", "epoch": 2, "actions": [{"type": "Held", "reason": "anchor mismatch"}]}
    ours, other = (public_row(Entry(6, at, anchor.HELD, held, "", "0" * 64))
                   for at in ("2026-12-26T22:00:04+00:00", "2027-01-02T22:00:04+00:00"))
    assert ours.our_restore and not other.our_restore and ours.reason == "anchor mismatch"


def test_wake_ups_and_daily_rechecks_are_listed(opened):
    _, client, folder = opened
    lines = [{"date": "2026-12-26", "answers": {"water": {"result": "same quote"}, "funeral": {"result": "call failed"}}},
             {"date": "2026-12-26", "answers": {"funeral": {"result": "same quote"}}}]
    (folder / "rechecks.jsonl").write_text("".join(json.dumps(line) + "\n" for line in lines))
    page = client.get("/proof").text
    assert re.search(r'<time datetime="2026-12-26">December 26</time></td><td>2 the same as recorded</td>', page)
    assert re.search(r'<tr><td><time datetime="[^"]+">January 20, 09:00</time></td><td>1</td><td>No copy outside this computer</td></tr>', page)


def test_lines_that_cannot_be_read_are_left_out(opened):
    _, client, folder = opened
    good = '{"date": "2026-12-26", "answers": {"water": {"result": "same quote"}}}'
    odd = ["", "[]", "{}", '{"date": 5, "answers": {}}', '{"date": "x", "answers": {}}', '{"date": "2026-12-27", "answers": {"water": 1}}',
           '{"date": "2026-12-27", "answers": []}', "\x00\xff", good[:40]]
    (folder / "rechecks.jsonl").write_bytes("\n".join([good, *odd]).encode("latin-1"))
    for path in ("/proof", "/"):
        assert client.get(path).status_code == 200
    page = client.get("/proof").text
    assert re.search(r'December 26</time></td><td>1 the same as recorded</td>', page) and "December 27</time></td><td>" not in page


def test_the_page_calls_no_connector(opened, monkeypatch):
    """With both connections set up, as on the Sprite, so that a call could go out."""
    engine, _, folder = opened
    calls = []

    def count(self, method, provider, path, **_):
        calls.append((method, provider, path))
        raise GatewayError(provider, "HTTP 403", 403)

    monkeypatch.setenv("ICM_GATEWAY_URL_TEMPLATE", "http://gateway.example/{provider}/{connection_id}/{path}")
    monkeypatch.setenv("ICM_CONNECTION_PINECONE", "example-a")
    monkeypatch.setenv("ICM_CONNECTION_OPENROUTER", "example-b")
    monkeypatch.setattr(HttpGateway, "request", count)
    with TestClient(create_app(Settings(data_dir=folder), clock=engine.clock)) as client:
        assert client.get("/").status_code == client.get("/proof").status_code == 200 and calls == []
        # The same app does call Pinecone when the family opens its link, so the count above means something.
        assert client.get(f"/f/{engine.active_token('secret-house', 'secret-person', 'family')}").status_code == 503
    assert calls and {provider for _, provider, _ in calls} == {"pinecone"}


def test_a_link_to_the_code_appears_only_when_an_address_is_set(opened, monkeypatch):
    engine, client, folder = opened
    assert "The code, the protocol" not in client.get("/proof").text
    assert "468 visits on 7 of 11 seeds, for up to 128 days" in client.get("/proof").text
    shown = create_app(Settings(data_dir=folder, repository="https://code.example/x"), clock=engine.clock)
    assert 'href="https://code.example/x"' in TestClient(shown).get("/proof").text


def test_the_numbers_are_those_of_the_stored_results():
    with_it, without = (json.loads(next(RESULTS.glob(f"m1b-{name}-anchor-20261228-*.json")).read_text(encoding="utf-8"))
                        for name in ("with", "without"))
    for result in with_it, without:
        assert (result["coverage"]["schedules"], result["coverage"]["restores"]) == (MEASURED["schedules"], MEASURED["restores"])
    assert with_it["main"] == {"released_against_the_rules": MEASURED["against_the_rules"],
                               "shown_while_closed": MEASURED["shown_while_closed"], "duplicate_deliveries": MEASURED["duplicates"]}
    assert without["main"] == {"released_against_the_rules": MEASURED["without_released"],
                               "shown_while_closed": MEASURED["without_shown"], "duplicate_deliveries": 0}
    assert with_it["known_limit"]["released_beyond_reach"] == MEASURED["known_limit"]
    seeds = [json.loads(p.read_text(encoding="utf-8")) for p in (RESULTS / "other-seeds").glob("*.json")]
    visits = [d["known_limit"]["shown_beyond_reach"] for d in seeds]
    assert MEASURED["other_seeds"] == {
        "visits": sum(visits), "with_visits": sum(n > 0 for n in visits), "seeds": len(seeds),
        "days": round(max(d["also"]["longest_open_against_the_rules_hours"] for d in seeds) / 24)}
    scored = (RESULTS / "m2-test-scored.txt").read_text(encoding="utf-8")
    counts = Counter(re.findall(r"^  test-\d\d +q\d\d +(\w+)", scored, re.M))
    assert counts == {"correct": MEASURED["correct"], "wrong": MEASURED["wrong"],
                      "wrongly_refused": MEASURED["wrongly_refused"], "rightly_refused": MEASURED["refused"]}
    assert MEASURED["correct"] + MEASURED["wrong"] + MEASURED["wrongly_refused"] == MEASURED["answerable"]
    assert MEASURED["refused"] == MEASURED["unanswerable"]
    assert f"'answer_text_missing_fact': {MEASURED['short_answer_misses_a_fact']}," in scored


# --- What the pages say about themselves ---


def test_only_public_pages_carry_a_preview_and_its_picture_has_a_full_address(opened, tmp_path):
    engine, _, folder = opened
    app = create_app(Settings(data_dir=folder, base_url="https://example.invalid"), clock=engine.clock)
    client = TestClient(app)
    for path in ("/", "/proof", "/demo"):
        page = client.get(path).text
        assert '<meta property="og:image" content="https://example.invalid/static/preview.png">' in page, path
        assert f'<meta property="og:url" content="https://example.invalid{path}">' in page
        assert '<meta name="twitter:card" content="summary_large_image">' in page
        assert re.search(r'<meta name="description" content="[^"]{60,200}">', page)
    token = lambda who, role: engine.active_token("secret-house", who, role)
    private = [f"/o/{token('owner', 'owner')}", f"/c/{token('contact', 'contact')}",
               f"/i/{token('secret-person', 'member')}", f"/f/{token('secret-person', 'family')}"]
    for path in (*private, "/nothing"):
        page = client.get(path).text
        assert "og:" not in page and "twitter:" not in page and 'name="description"' not in page
    picture = client.get("/static/preview.png")
    assert picture.headers["content-type"] == "image/png" and len(picture.content) < 300_000
    assert (int.from_bytes(picture.content[16:20]), int.from_bytes(picture.content[20:24])) == (1200, 630)


def test_the_page_says_that_everyone_is_made_up_only_when_that_is_set(opened):
    engine, client, folder = opened
    assert "Everyone here is made up" not in client.get("/").text and "One household runs here" in client.get("/proof").text
    told = TestClient(create_app(Settings(data_dir=folder, made_up=True), clock=engine.clock))
    assert "Everyone here is made up" in told.get("/").text and "One made-up household runs here" in told.get("/proof").text
    env = {"ICM_DATA_DIR": str(folder.resolve())}
    assert not Settings.from_env(env).made_up and Settings.from_env(env | {"ICM_MADE_UP": "1"}).made_up
