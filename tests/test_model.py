"""Method D: a free model behind the quote check, with a pretend gateway."""

import json
from pathlib import Path

import httpx
import pytest

from binder.answer import NOT_FOUND, Answer, Verdict
from binder.documents import split
from binder.model import PATH, FreeModel, ModelAnswerer, ModelLimit
from binder.search import WordSearch
from binder.sources import LocalFolder
from gateway.client import FakeGateway, GatewayError

CHUNKS = [c for d in LocalFolder(Path(__file__).parent.parent / "demo" / "binder").documents() for c in split(d)]
QUOTE = "The **original signed will** is in the vault at Alden & Frost, 12 Court Street, Fernhill."
GOOD = {"answerable": True, "quote": QUOTE, "answer": "It is in the vault at Alden & Frost."}
QUESTION = "Where is the original will?"
FREE = "example/model:free"


class Pretend(FakeGateway):
    """Gives the replies one after another."""

    def __init__(self, *replies):
        super().__init__()
        self.waiting = list(replies)

    def request(self, method, provider, path, **options):
        self.calls.append((method, provider, path, options))
        reply = self.waiting.pop(0)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, dict):
            reply = {"model": "example/model-2026:free", "choices": [{"message": {"content": json.dumps(reply)}}]}
        return httpx.Response(200, json=reply) if not isinstance(reply, httpx.Response) else reply


class Without:
    answer = Answer("without a model", (), Verdict.ANSWERED)

    def ask(self, question):
        return self.answer


def answerer(*replies, max_calls=10, **options):
    gateway, waits = Pretend(*replies), []
    model = FreeModel(gateway, FREE, max_calls=max_calls, sleep=waits.append)
    return ModelAnswerer(WordSearch(CHUNKS), model, Without(), **options), gateway, waits


@pytest.mark.parametrize("id", ["example/model", "~example/model:free", "example/model:free:nitro", "openrouter/auto", ":free", ""])
def test_a_model_that_could_cost_money_is_refused_before_any_call(id):
    gateway = Pretend()
    with pytest.raises(ValueError):
        FreeModel(gateway, id, max_calls=1)
    assert not gateway.calls


def test_a_good_answer_is_shown_with_its_quote():
    asking, gateway, _ = answerer(GOOD)
    answer = asking.ask(QUESTION)
    assert answer.verdict is Verdict.ANSWERED and answer.text == GOOD["answer"]
    assert [(c.document, c.quote) for c in answer.citations] == [("09-will-and-legal-papers.md", QUOTE)]
    assert not asking.why and asking.model.answered_by == {"example/model-2026:free"}
    method, provider, path, options = gateway.calls[0]
    assert (method, provider, path) == ("POST", "openrouter", PATH) and "headers" not in options
    body = options["json"]
    assert body["model"] == FREE and body["temperature"] == 0 and body["seed"] == 20261226
    assert body["response_format"]["json_schema"]["strict"] and body["provider"] == {"require_parameters": True}


def test_no_answer_in_the_passages_is_a_refusal_and_not_a_fallback():
    asking, _, _ = answerer({"answerable": False, "quote": "", "answer": ""})
    assert asking.ask(QUESTION) == Answer(NOT_FOUND, (), Verdict.REFUSED) and not asking.why


@pytest.mark.parametrize("reply, reason", [
    (GOOD | {"quote": "The will is at the bank."}, "quote"),
    (GOOD | {"quote": ""}, "quote"),
    (GOOD | {"answer": " "}, "quote"),
    ({"answerable": "yes", "quote": QUOTE, "answer": "x"}, "BadReply"),
    ({"answerable": True}, "BadReply"),
    (["not", "a", "reply"], "BadReply"),
    (httpx.Response(200, text="<html>"), "BadReply"),
    (httpx.Response(200, json={"choices": [{"message": {"content": None}}]}), "BadReply"),
    (httpx.Response(200, json={"choices": [{"message": {"content": '{"answerable": tr'}}]}), "BadReply"),
    (GatewayError("openrouter", "HTTP 404", 404), "GatewayError"),
    (GatewayError("openrouter", "HTTP 429", 429), "limit"),
    (httpx.Response(200, json={"error": {"code": 429, "message": "x"}}), "limit"),
])
def test_everything_else_is_answered_without_the_model(reply, reason):
    asking, gateway, _ = answerer(reply)
    assert asking.ask(QUESTION) is Without.answer
    assert reason in asking.why[QUESTION] and len(gateway.calls) == asking.model.calls == 1


def test_a_failed_call_is_tried_once_more_and_no_further():
    down = GatewayError("openrouter", "ReadTimeout")
    asking, gateway, waits = answerer(down, GOOD)
    assert asking.ask(QUESTION).text == GOOD["answer"] and len(gateway.calls) == 2 and waits == [3.5]
    asking, gateway, _ = answerer(down, GatewayError("openrouter", "HTTP 502", 502), GOOD)
    assert asking.ask(QUESTION) is Without.answer and len(gateway.calls) == 2


def test_the_budget_is_never_exceeded():
    asking, gateway, _ = answerer(GOOD, GOOD, GOOD, max_calls=2)
    for _ in range(4):
        asking.ask(QUESTION)
    assert len(gateway.calls) == 2 and "budget" in asking.why[QUESTION]
    asking, gateway, _ = answerer(GatewayError("openrouter", "HTTP 429", 429), GOOD, stop_at_limit=True)
    with pytest.raises(ModelLimit):
        asking.ask(QUESTION)
    assert len(gateway.calls) == 1


@pytest.mark.parametrize("limit", [GatewayError("openrouter", "HTTP 429", 429), httpx.Response(200, json={"error": {"code": 429}})])
def test_the_first_429_ends_all_calls(limit):
    asking, gateway, _ = answerer(limit, GOOD, GOOD)
    for _ in range(3):
        assert asking.ask(QUESTION) is Without.answer
    assert len(gateway.calls) == 1
