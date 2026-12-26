"""Answers a question from the binder, or says it is not there.

question -> search -> model proposes an answer with quotes -> code checks every quote

The model only proposes. An answer is shown only if every quote it gives is really in the
passage it names. No quote, a wrong quote or a reply we cannot read all end the same way:
"I could not find that in the binder."
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from enum import Enum
from typing import Any, Protocol

from binder.documents import Chunk

NOT_FOUND = "I could not find that in the binder."
TOP_K = 6
# A quote has to say something. "the" is in every document and proves nothing.
MIN_QUOTE_CHARS = 4


class Retriever(Protocol):
    def search(self, question: str, k: int) -> list[Chunk]: ...


class AnswerModel(Protocol):
    model_id: str

    def propose(self, question: str, chunks: list[Chunk]) -> dict[str, Any]:
        """Return {"answer": str, "citations": [{"chunk_id": str, "quote": str}]}
        or {"refusal": true}."""


class Verdict(str, Enum):
    ANSWERED = "answered"
    REFUSED = "refused"  # the model said the binder does not cover it, or search found nothing
    QUOTE_REJECTED = "quote_rejected"  # the check threw the answer out


@dataclass(frozen=True)
class Citation:
    chunk_id: str
    document: str
    title: str
    quote: str


@dataclass(frozen=True)
class Answer:
    text: str
    citations: tuple[Citation, ...]
    verdict: Verdict


def ask(question: str, retriever: Retriever, model: AnswerModel, k: int = TOP_K) -> Answer:
    chunks = retriever.search(question, k)
    if not chunks:
        return Answer(NOT_FOUND, (), Verdict.REFUSED)
    return check(model.propose(question, chunks), chunks)


def check(proposal: Any, chunks: list[Chunk]) -> Answer:
    rejected = Answer(NOT_FOUND, (), Verdict.QUOTE_REJECTED)
    if not isinstance(proposal, dict):
        return rejected
    if proposal.get("refusal"):
        return Answer(NOT_FOUND, (), Verdict.REFUSED)
    text, cited = proposal.get("answer"), proposal.get("citations")
    if not isinstance(text, str) or not text.strip() or not isinstance(cited, list) or not cited:
        return rejected

    by_id = {chunk.id: chunk for chunk in chunks}
    citations = []
    for item in cited:
        if not isinstance(item, dict):
            return rejected
        chunk, quote = by_id.get(item.get("chunk_id")), item.get("quote")
        if chunk is None or not isinstance(quote, str) or not quote_is_in(quote, chunk.text):
            return rejected
        citations.append(Citation(chunk.id, chunk.document, chunk.title, quote.strip()))
    return Answer(text.strip(), tuple(citations), Verdict.ANSWERED)


def quote_is_in(quote: str, text: str) -> bool:
    needle = normalize(quote)
    return len(needle) >= MIN_QUOTE_CHARS and needle in normalize(text)


def normalize(text: str) -> str:
    """Ignore case, spacing and the ways one character can be encoded. Nothing else."""
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())
