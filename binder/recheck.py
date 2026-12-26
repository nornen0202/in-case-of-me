"""Once a day the agent asks the page's questions again, the way they were asked when measured.

The page goes on showing the recorded answers. This only finds out whether the model would still
point to the same line. Each question gets one search and one model call, without another try
and without the fallback, and everything stops after a minute. Questions that could not be
checked are asked once more, hours later (`app.manage.ask_again`).
"""

from __future__ import annotations

import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable
from datetime import datetime

from binder.answer import NOT_FOUND, Answer, Verdict, normalize
from binder.desk import Desk
from binder.documents import Chunk
from binder.methods import CHOSEN, pinecone
from binder.model import FreeModel, ModelAnswerer
from gateway.client import Gateway, GatewayError

SECONDS = 60
CALL_SECONDS = 55  # the gateway handed to `recheck` has to give up by then
MOST_CALLS = 6

SAME, REFUSED_AGAIN = "same quote", "refused again"
CHANGED = ("another quote", "refused this time", "answered this time")
NOT_CHECKED = ("call failed", "quote not in the documents", "not finished in time")


class _NoFallback:
    def ask(self, question: str) -> Answer:
        return Answer(NOT_FOUND, (), Verdict.QUOTE_REJECTED)


def recheck(
    desk: Desk, chunks: list[Chunk], gateway: Gateway, now: Callable[[], datetime], ids: Iterable[str] | None = None
) -> dict[str, dict]:
    """By the button's id: what came out, when, how long it took and which model replied."""
    ids = list(desk.questions if ids is None else ids)
    if len(ids) > MOST_CALLS:
        raise ValueError(f"at most {MOST_CALLS} questions at a time")
    ends = time.monotonic() + SECONDS
    done: dict[str, dict] = {}

    def ask(id: str) -> None:
        recorded, began, at = desk.ask(id), time.monotonic(), now()
        model = FreeModel(gateway, CHOSEN.with_model, max_calls=1, retry=False)
        asking = ModelAnswerer(pinecone("passages", gateway, chunks, 0.0, attempts=1), model, _NoFallback())
        try:
            answer = asking.ask(recorded.question)
            failed = bool(asking.call_failed)
        except GatewayError:
            answer, failed = None, True
        done[id] = {
            "result": "call failed" if failed else _compare(recorded.answer, answer),
            "at": at.isoformat(timespec="seconds"), "seconds": round(time.monotonic() - began, 1),
            "model": next(iter(model.answered_by), None), "calls": model.calls,
        }

    # Side by side, because one answer alone can take most of the minute. The threads do not
    # keep the process alive if a reply never comes.
    threads = [threading.Thread(target=ask, args=(id,), daemon=True) for id in ids]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(max(0.0, ends - time.monotonic()))
    late = {"result": "not finished in time", "at": now().isoformat(timespec="seconds"), "calls": 1}
    return {id: dict(done.get(id, late)) for id in ids}


def _compare(recorded: Answer, answer: Answer) -> str:
    if answer.verdict is Verdict.QUOTE_REJECTED:
        return "quote not in the documents"
    if answer.verdict is Verdict.REFUSED:
        return "refused this time" if recorded.citations else REFUSED_AGAIN
    if not recorded.citations:
        return "answered this time"
    quotes = [[(c.document, normalize(c.quote)) for c in a.citations] for a in (recorded, answer)]
    return SAME if quotes[0] == quotes[1] else "another quote"


def not_checked(ids: Iterable[str], results: dict[str, dict]) -> list[str]:
    return [id for id in ids if results.get(id, {}).get("result", NOT_CHECKED[0]) in NOT_CHECKED]


def in_words(results: dict[str, dict]) -> str:
    """For the public page: how many of each."""
    counted = Counter(
        "the same as recorded" if r["result"] in (SAME, REFUSED_AGAIN)
        else "different" if r["result"] in CHANGED else "not checked"
        for r in results.values()
    )
    return ", ".join(f"{n} {what}" for what, n in counted.items())


def line_for(result: dict | None) -> str:
    """One line under the recorded answer."""
    text = {
        SAME: "the model chose the same quote",
        REFUSED_AGAIN: "the model again found no answer",
        "another quote": "the model chose another quote. You see the recorded answer",
        "refused this time": "the model found no answer this time. You see the recorded answer",
        "answered this time": "the model gave an answer this time. You see the recorded refusal",
    }.get(result["result"] if result else "")
    return f"asked again, {text}." if text else "this question could not be asked again."
