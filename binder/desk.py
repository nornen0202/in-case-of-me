"""Answers a fixed list of questions about one binder.

Search goes through the connector. If that fails, the same question is answered with the
word search that runs here, and the reply says so.

The hosted reranker allows 500 requests a month on the free plan, and the app's process ends
each time the Sprite sleeps. So answers are kept in a file, under the version of the binder
and the settings they were made with, and each question is searched once per version.
"""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Protocol

from binder.answer import Answer, Verdict, check
from binder.documents import Chunk
from binder.extract import Extractor
from binder.methods import CHOSEN, Chosen, extractor, pinecone, searched_chunks, version
from binder.search import WordSearch
from gateway.client import Gateway, GatewayError, GatewaySettings, HttpGateway


class Asks(Protocol):
    def ask(self, question: str) -> Answer: ...


@dataclass(frozen=True)
class Reply:
    question: str
    answer: Answer
    searched_with: str


class Desk:
    def __init__(
        self,
        questions: Mapping[str, str],
        chunks: list[Chunk],
        people: Iterable[str] = (),
        *,
        gateway: Gateway | None = None,
        chosen: Chosen | None = CHOSEN,
        saved: Path | None = None,
    ) -> None:
        self.questions = dict(questions)
        people = tuple(people)
        self._backup = Extractor(WordSearch(chunks), chunks, people)
        self._main: Asks | None = None
        self._saved, self._known, self._lock = saved, {}, threading.Lock()
        if gateway and chosen:
            # A visitor is waiting, so give up sooner than a batch job would.
            search = pinecone(chosen.method, gateway, chunks, chosen.min_score, attempts=2)
            self._main = extractor(chosen.method, search, chunks, people, chosen.picking)
            self._chunks = searched_chunks(chosen.method, chunks)
            self._version = version(chosen, chunks)
            self._known = self._load()

    def ask(self, question_id: str) -> Reply:
        """KeyError for a question that is not on the list."""
        question = self.questions[question_id]
        with self._lock:
            if question in self._known:
                return Reply(question, self._known[question], "Pinecone")
            if self._main:
                try:
                    answer = self._main.ask(question)
                except GatewayError:
                    pass  # not kept, so the next visitor's question goes to the connector again
                else:
                    self._known[question] = answer
                    self._save()
                    return Reply(question, answer, "Pinecone")
        return Reply(question, self._backup.ask(question), "word match")

    def _load(self) -> dict[str, Answer]:
        """Kept answers of this version. Their quotes are checked again before use."""
        try:
            kept = json.loads(self._saved.read_text(encoding="utf-8")) if self._saved else {}
            if kept.get("version") != self._version:
                return {}
            known = {}
            for question, answer in kept["answers"].items():
                proposal = {"answer": answer["text"], "citations": answer["citations"]}
                if answer["verdict"] == Verdict.REFUSED:
                    proposal = {"refusal": True}
                checked = check(proposal, self._chunks)
                if checked.verdict == answer["verdict"]:
                    known[question] = checked
            return known
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return {}  # only a cache: ask again

    def _save(self) -> None:
        if not self._saved:
            return
        content = {"version": self._version, "answers": {q: asdict(a) for q, a in self._known.items()}}
        new = self._saved.with_suffix(".new")
        try:
            new.write_text(json.dumps(content), encoding="utf-8")
            os.replace(new, self._saved)
        except OSError:
            pass  # the answer itself is fine


def gateway_from_env() -> Gateway | None:
    settings = GatewaySettings.from_env()
    if not (settings.url_template and settings.connections.get("pinecone")):
        return None
    return HttpGateway(settings, timeout=8)
