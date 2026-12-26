"""The buttons of the try-it page and the answers prepared for them.

The answers were recorded when the method was measured and are committed in demo/answers.json
(ops/prepare_answers.py). This module only reads that file. Pressing a button calls no model
and no search service, and everybody sees the same answer.

Every quote is looked up in the documents again when the file is read. A question whose quote
is not in the document it names is not offered.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from binder.answer import NOT_FOUND, Answer, Verdict, check, quote_is_in
from binder.documents import Chunk


@dataclass(frozen=True)
class Reply:
    question: str
    answer: Answer
    written_by: str  # a model id


class Desk:
    def __init__(self, prepared: Path, chunks: list[Chunk]) -> None:
        self._replies: dict[str, Reply] = {}
        for button in json.loads(prepared.read_text(encoding="utf-8")):
            citations = []
            for cited in button["citations"]:
                found = (c.id for c in chunks if c.document == cited["document"] and quote_is_in(cited["quote"], c.text))
                citations.append({"chunk_id": next(found, None), "quote": cited["quote"]})
            proposal = {"refusal": True} if button["answer"] == NOT_FOUND else {
                "answer": button["answer"], "citations": citations,
            }
            answer = check(proposal, chunks)
            if answer.verdict is not Verdict.QUOTE_REJECTED:
                self._replies[button["id"]] = Reply(button["question"], answer, button["written_by"])
        self.questions = {id: reply.question for id, reply in self._replies.items()}

    def ask(self, question_id: str) -> Reply:
        """KeyError for a question that is not on the page."""
        return self._replies[question_id]
