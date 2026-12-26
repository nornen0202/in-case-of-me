"""Method D: a free model behind the quote check, with a pretend gateway."""

import json
from pathlib import Path

import httpx
import pytest

from binder.answer import NOT_FOUND, Answer, Verdict
from binder.documents import split
from binder.model import PATH, CallFailed, FreeModel, GiveUp, ModelAnswerer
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
    assert not (asking.call_failed or asking.not_usable) and asking.model.answered_by == {"example/model-2026:free"}
    method, provider, path, options = gateway.calls[0]
    assert (method, provider, path) == ("POST", "openrouter", PATH) and "headers" not in options
    body = options["json"]
    assert body["model"] == FREE and body["temperature"] == 0 and body["seed"] == 20261226
    assert body["response_format"]["json_schema"]["strict"] and body["provider"] == {"require_parameters": True}


def test_no_answer_in_the_passages_is_a_refusal_and_not_a_fallback():
    asking, _, _ = answerer({"answerable": False, "quote": "", "answer": ""})
    assert asking.ask(QUESTION) == Answer(NOT_FOUND, (), Verdict.REFUSED) and not (asking.call_failed or asking.not_usable)


@pytest.mark.parametrize("reply, reason", [
    (GOOD | {"quote": "The will is at the bank."}, "quote"),
    (GOOD | {"quote": ""}, "quote"),
    (GOOD | {"answer": " "}, "quote"),
    ({"answerable": "yes", "quote": QUOTE, "answer": "x"}, "form"),
    ({"answerable": True}, "form"),
    (["not", "a", "reply"], "form"),
    (httpx.Response(200, text="<html>"), "form"),
    (httpx.Response(200, json={"choices": [{"message": {"content": None}}]}), "form"),
    (httpx.Response(200, json={"choices": [{"message": {"content": '{"answerable": tr'}}]}), "form"),
])
def test_a_reply_that_cannot_be_used_counts_apart_from_a_failed_call(reply, reason):
    asking, gateway, _ = answerer(reply)
    assert asking.ask(QUESTION) is Without.answer
    assert reason in asking.not_usable[QUESTION] and not asking.call_failed
    assert len(gateway.calls) == asking.model.calls == 1


def refused(status, headers=None, **error):
    response = httpx.Response(status, headers=headers, json={"error": {"code": status, **error}})
    return GatewayError("openrouter", f"HTTP {status}", status, response)


@pytest.mark.parametrize("failure, waited", [
    (GatewayError("openrouter", "ReadTimeout"), 30), (refused(429), 30), (refused(429, {"Retry-After": "7"}), 7),
    (refused(502), 30), (httpx.Response(200, json={"error": {"code": 429, "message": "x"}}), 30),
])
def test_a_failed_call_is_tried_once_more_after_waiting(failure, waited):
    asking, gateway, waits = answerer(failure, GOOD)
    assert asking.ask(QUESTION).text == GOOD["answer"] and len(gateway.calls) == 2
    assert waits == [waited, 3.5] and not asking.call_failed
    asking, gateway, _ = answerer(failure, failure, GOOD)
    assert asking.ask(QUESTION) is Without.answer and len(gateway.calls) == 2
    assert QUESTION in asking.call_failed and not asking.not_usable


@pytest.mark.parametrize("failure", [refused(404), refused(400), refused(429, {"Retry-After": "40000"})])
def test_no_second_try_where_it_cannot_help(failure):
    asking, gateway, waits = answerer(failure, GOOD)
    assert asking.ask(QUESTION) is Without.answer and len(gateway.calls) == 1 and not waits


def test_the_reason_for_a_429_is_kept_without_the_rest_of_the_reply():
    failure = refused(429, {"Retry-After": "7", "X-RateLimit-Remaining": "0", "Set-Cookie": "private"}, message="busy",
                      metadata={"provider_name": "Some Host", "limit_source": "upstream", "raw": "private"})
    gateway = Pretend(failure)
    model = FreeModel(gateway, FREE, max_calls=5, retry=False)
    with pytest.raises(CallFailed):
        model.ask(QUESTION, CHUNKS[:1])
    assert len(gateway.calls) == 1 and model.failures == [{
        "what": "HTTP 429", "code": 429, "message": "busy", "provider_name": "Some Host", "limit_source": "upstream",
        "headers": {"retry-after": "7", "x-ratelimit-remaining": "0"}, "wait": 7.0}]


def test_the_budget_is_never_exceeded():
    asking, gateway, _ = answerer(GOOD, GOOD, GOOD, max_calls=2)
    asking.ask(QUESTION), asking.ask(QUESTION)
    with pytest.raises(GiveUp):
        asking.ask(QUESTION)
    assert len(gateway.calls) == 2


def test_three_questions_without_a_reply_end_the_run():
    asking, gateway, _ = answerer(*[refused(429)] * 9, max_calls=99, give_up_at=3)
    asking.ask("one"), asking.ask("two")
    with pytest.raises(GiveUp):
        asking.ask("three")
    assert len(gateway.calls) == 6
