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
from app.proof import MEASURED, public_row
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
from gateway.client import HttpGateway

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
    assert re.findall(r'<span class="hash">.*?</span>(\w+)</span>', page) == [r.hash[:8] for r in rows[::-1]][:60]
    assert f"{len(rows)} rows, chain intact" in page and "ContactConfirm" in page


def test_a_row_of_an_unknown_kind_or_with_new_details_says_nothing_about_them():
    data = {"phase": "SECRET", "round": "secret", "missed": 2, "epoch": None, "note": "secret",
            "actions": [{"type": "Held", "reason": "secret"}, {"type": "Notify", "key": "secret"}, "secret"]}
    row = public_row(Entry(7, T0.isoformat(), "SecretKind", data, "0" * 64, "ab" * 32))
    assert "secret" not in repr(row).lower()
    assert (row.kind, row.phase, row.round, row.missed, row.reason, row.hash) == ("Other", None, None, 2, None, "abababab")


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
    assert re.search(r"<time>2026-12-26</time></td><td>2 the same as recorded</td>", page)
    assert re.search(r"<tr><td>2027-01-20 09:00</td><td>1</td><td>No copy outside this computer</td></tr>", page)


def test_the_page_calls_no_connector(opened, monkeypatch):
    calls = []
    monkeypatch.setattr(HttpGateway, "request", lambda self, *a, **_: calls.append(a))
    assert opened[1].get("/proof").status_code == 200 and calls == []


def test_a_link_to_the_code_appears_only_when_an_address_is_set(opened, monkeypatch):
    engine, client, folder = opened
    assert "The code, the protocol" not in client.get("/proof").text
    shown = create_app(Settings(data_dir=folder, repository="https://code.example/x"), clock=engine.clock)
    assert 'href="https://code.example/x"' in TestClient(shown).get("/proof").text


def test_the_numbers_are_those_of_the_stored_results():
    with_it, without = (json.loads(next(RESULTS.glob(f"m1b-{name}-anchor-*.json")).read_text(encoding="utf-8"))
                        for name in ("with", "without"))
    for result in with_it, without:
        assert (result["coverage"]["schedules"], result["coverage"]["restores"]) == (MEASURED["schedules"], MEASURED["restores"])
    assert with_it["main"] == {"released_against_the_rules": MEASURED["against_the_rules"],
                               "shown_while_closed": MEASURED["shown_while_closed"], "duplicate_deliveries": MEASURED["duplicates"]}
    assert without["main"] == {"released_against_the_rules": MEASURED["without_released"],
                               "shown_while_closed": MEASURED["without_shown"], "duplicate_deliveries": 0}
    assert with_it["known_limit"]["released_beyond_reach"] == MEASURED["known_limit"]
    scored = (RESULTS / "m2-test-scored.txt").read_text(encoding="utf-8")
    counts = Counter(re.findall(r"^  test-\d\d +q\d\d +(\w+)", scored, re.M))
    assert counts == {"correct": MEASURED["correct"], "wrong": MEASURED["wrong"],
                      "wrongly_refused": MEASURED["wrongly_refused"], "rightly_refused": MEASURED["refused"]}
    assert MEASURED["correct"] + MEASURED["wrong"] + MEASURED["wrongly_refused"] == MEASURED["answerable"]
    assert MEASURED["refused"] == MEASURED["unanswerable"]
