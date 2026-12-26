"""The daily recheck, what the last wake-up did, and the pages that show them."""

import json
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from app import manage
from app.record import RecordFile
from binder import recheck as rc
from binder.desk import Desk
from binder.documents import split
from binder.methods import CHOSEN
from binder.sources import LocalFolder
from core.clock import SimulatedClock
from gateway.client import GatewayError

ROOT = Path(__file__).parent.parent
CHUNKS = [c for d in LocalFolder(ROOT / "demo" / "binder").documents() for c in split(d)]
BUTTONS = json.loads((ROOT / "demo" / "answers.json").read_text(encoding="utf-8"))
DESK = Desk(ROOT / "demo" / "answers.json", CHUNKS)
T0 = datetime(2027, 1, 4, 9, tzinfo=timezone.utc)


class Services:
    """Pinecone finds the right passage. The model repeats the recorded answer unless told otherwise."""

    def __init__(self, **replies):
        self.replies, self.calls, self.lock = replies, [], threading.Lock()

    def request(self, method, provider, path, **options):
        with self.lock:
            self.calls.append(provider)
        body = options["json"]
        if provider == "pinecone":
            button = next(b for b in BUTTONS if b["question"] == body["query"]["inputs"]["text"])
            document = button["citations"][0]["document"] if button["citations"] else CHUNKS[0].document
            hits = [{"_id": c.id, "_score": 0.5} for c in CHUNKS if c.document == document]
            return httpx.Response(200, json={"result": {"hits": hits}})
        asked = body["messages"][1]["content"]
        assert body["model"] == CHOSEN.with_model
        button = next(b for b in BUTTONS if b["question"] in asked)
        quote = button["citations"][0]["quote"] if button["citations"] else ""
        said = self.replies.get(button["id"], {"answerable": bool(quote), "quote": quote, "answer": "Other words."})
        if callable(said):
            said = said()
        if isinstance(said, Exception):
            raise said
        content = {"model": CHOSEN.with_model, "choices": [{"message": {"content": json.dumps(said)}}]}
        return httpx.Response(200, json=content)


def ask(services):
    return rc.recheck(DESK, CHUNKS, services, lambda: T0)


def test_each_question_costs_one_search_and_one_call():
    services = Services()
    results = ask(services)
    assert list(results) == [b["id"] for b in BUTTONS]
    assert {r["result"] for r in results.values()} == {rc.SAME, rc.REFUSED_AGAIN}
    assert services.calls.count("pinecone") == services.calls.count("openrouter") == 6
    assert all(r["model"] == CHOSEN.with_model and r["calls"] == 1 for r in results.values())
    assert rc.in_words(results) == "6 the same as recorded"


def test_every_other_outcome_has_its_name_and_nothing_is_tried_twice():
    no = {"answerable": False, "quote": "", "answer": ""}
    services = Services(**{
        "life-insurance": GatewayError("openrouter", "HTTP 429", 429),
        "late-fee": {"answerable": True, "quote": "Harborlight", "answer": "x"},
        "passwords": no,
        "water": {"answerable": True, "quote": "Made up by the model.", "answer": "x"},
        "funeral-home": {"answerable": True, "quote": CHUNKS[0].text[:60], "answer": "x"},
    })
    results = {id: r["result"] for id, r in ask(services).items()}
    assert results == {
        "life-insurance": "call failed", "late-fee": "another quote", "passwords": "refused this time",
        "water": "quote not in the documents", "funeral": rc.SAME, "funeral-home": "answered this time",
    }
    assert services.calls.count("pinecone") == services.calls.count("openrouter") == 6


def test_a_reply_that_never_comes_does_not_hold_up_the_rest(monkeypatch):
    monkeypatch.setattr(rc, "SECONDS", 1)
    began = time.monotonic()
    results = ask(Services(water=lambda: time.sleep(3)))
    assert time.monotonic() - began < 2
    assert results["water"]["result"] == "not finished in time" and results["funeral"]["result"] == rc.SAME


def test_more_questions_than_the_daily_limit_are_refused(monkeypatch):
    monkeypatch.setattr(rc, "MOST_CALLS", 5)
    services = Services()
    with pytest.raises(ValueError):
        ask(services)
    assert services.calls == []


@pytest.fixture
def connected(monkeypatch):
    services = Services()
    monkeypatch.setenv("ICM_GATEWAY_URL_TEMPLATE", "http://gateway.example/{provider}/{connection_id}/{path}")
    monkeypatch.setenv("ICM_CONNECTION_PINECONE", "example-a")
    monkeypatch.setenv("ICM_CONNECTION_OPENROUTER", "example-b")
    monkeypatch.setattr(manage, "HttpGateway", lambda *a, **k: services)
    return services


def test_only_the_first_tick_of_a_day_asks_again(tmp_path, connected, monkeypatch):
    record, clock = RecordFile(tmp_path), SimulatedClock(T0)
    for _ in range(30):  # hourly, from 9:00 on one day to 14:00 on the next
        manage.ask_again(tmp_path, record, clock)
        clock.advance(timedelta(hours=1))
    assert connected.calls.count("openrouter") == 12
    days = [json.loads(line) for line in (tmp_path / "rechecks.jsonl").read_text().splitlines()]
    assert [d["date"] for d in days] == ["2027-01-04", "2027-01-05"]
    assert record.read().recheck == days[-1]


def test_a_recheck_that_dies_is_not_repeated_the_same_day(tmp_path, connected, monkeypatch):
    record, clock = RecordFile(tmp_path), SimulatedClock(T0)
    monkeypatch.setattr(manage, "recheck", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt))
    with pytest.raises(KeyboardInterrupt):
        manage.ask_again(tmp_path, record, clock)
    manage.ask_again(tmp_path, record, clock)
    assert record.read().recheck == {"date": "2027-01-04", "answers": {}}


def test_without_both_connections_nothing_is_asked(tmp_path, connected, monkeypatch):
    monkeypatch.delenv("ICM_CONNECTION_OPENROUTER")
    manage.ask_again(tmp_path, RecordFile(tmp_path), SimulatedClock(T0))
    assert connected.calls == [] and RecordFile(tmp_path).read().recheck == {}


@pytest.mark.parametrize("content", ["", "{", "[]", '{"other": 1}'])
def test_a_broken_record_counts_as_none(tmp_path, content):
    (tmp_path / "last-run.json").write_text(content)
    assert RecordFile(tmp_path).read().run == {}
