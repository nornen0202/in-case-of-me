"""Answers with the binder's own lines, picked by code. No language model.

question -> passages with scores -> the lines that cover the question -> quote check

It refuses when the best passage scores too low, when the lines it found leave out too much
of the question, or when the question asks for an amount or a number and none is there.
This is also what the app falls back to when a model is out of quota or fails.

There are two ways to get from a question to a line. `Extractor` searches passages and picks
lines by the words they share with the question. `LineExtractor` searches the lines
themselves. Which one the app uses is decided on the tuning set (docs/PROTOCOL.md, M2).
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

from binder.answer import NOT_FOUND, TOP_K, Answer, Verdict, check
from binder.documents import Chunk
from binder.search import Hit, Search
from binder.words import Weights, terms

LONGEST_LINE = 350  # characters; a longer paragraph is offered sentence by sentence


@dataclass(frozen=True)
class Picking:
    """How lines are chosen. The search has its own threshold, `min_score`."""

    # How much of the question the best line has to cover, with its heading and title.
    min_coverage: float = 0.5
    max_lines: int = 3
    # A further line is added if its score is at least this share of the best one.
    nearly_as_good: float = 0.85
    # What the heading and the title say counts, but less than what the line itself says.
    from_heading: float = 0.85


# What kind of thing a question asks for, and how to see that a line has it.
KINDS = (
    (re.compile(r"\bhow much\b|\bwhat does .* cost\b|\bcosts?\b"), re.compile(r"\$\s?\d")),
    (re.compile(r"\b(?:phone|what) number\b|\bnumber (?:do|should|can) i call\b"), re.compile(r"\b\d{3}-\d{3}-\d{4}\b")),
    (re.compile(r"\bhow long\b"), re.compile(r"(?i)\b(?:days?|weeks?|months?|years?|hours?)\b")),
)


@dataclass(frozen=True)
class Line:
    chunk: Chunk
    quote: str  # exactly as in the document
    order: int
    score: float
    covers: float


class Extractor:
    def __init__(self, search: Search, chunks: Iterable[Chunk], people: Iterable[str] = (),
                 picking: Picking = Picking()) -> None:
        """`people` are the names of the binder's writer. She writes "I", so asking about her
        by name must not count as a word that is missing."""
        self.search, self.people, self.picking = search, tuple(people), picking
        self._weights = Weights(f"{c.title} {c.text}" for c in chunks)

    def ask(self, question: str, k: int = TOP_K) -> Answer:
        hits = self.search.search(question, k)
        lines = self._pick(question, hits)
        if not lines:
            return Answer(NOT_FOUND, (), Verdict.REFUSED)
        return check(
            {
                "answer": "\n".join(plain(line.quote) for line in lines),
                "citations": [{"chunk_id": line.chunk.id, "quote": line.quote} for line in lines],
            },
            [hit.chunk for hit in hits],
        )

    def _pick(self, question: str, hits: list[Hit]) -> list[Line]:
        if not hits or hits[0].score < self.search.min_score:
            return []
        asked = set(terms(question, self.people))
        kinds = [shown for wanted, shown in KINDS if wanted.search(question.casefold())]
        lines = [line for hit in hits for line in self._lines(hit, hits[0].score, asked)]
        if not asked or not lines:
            return []

        # A line with the kind of thing that was asked for goes before one without it.
        def rank(line: Line) -> tuple[float, float]:
            return line.score + 0.15 * sum(bool(k.search(line.quote)) for k in kinds), -line.order

        best = max(lines, key=rank)
        if best.covers < self.picking.min_coverage:
            return []
        same_passage = [n for n in lines if n.chunk.id == best.chunk.id]
        picked = [best]
        for kind in kinds:
            if not any(kind.search(n.quote) for n in picked):
                having = [n for n in same_passage if kind.search(n.quote)]
                if not having:
                    return []
                picked.append(max(having, key=rank))
        for line in sorted(lines, key=rank, reverse=True):
            if len(picked) >= self.picking.max_lines:
                break
            if line not in picked and line.score >= self.picking.nearly_as_good * best.score:
                picked.append(line)
        return sorted(picked, key=lambda n: (n.chunk.id != best.chunk.id, n.chunk.id, n.order))

    def _lines(self, hit: Hit, top: float, asked: set[str]) -> list[Line]:
        around = set(terms(f"{hit.chunk.title} {hit.chunk.section}"))
        found = []
        for order, (quote, header) in enumerate(split_lines(hit.chunk.text)):
            own = set(terms(quote)) | set(terms(header))
            if not asked & set(terms(quote)) and not re.search(r"\d", quote):
                continue
            covers = self._weights.share(asked, own | around)
            by_itself = self._weights.share(asked, own)
            score = by_itself + self.picking.from_heading * (covers - by_itself)
            found.append(Line(hit.chunk, quote, order, score * hit.score / top, covers))
        return found


class LineExtractor:
    """The search runs over single lines (`line_chunks`), so a hit already is the quote."""

    CANDIDATES = 12

    def __init__(self, search: Search, picking: Picking = Picking()) -> None:
        self.search, self.picking = search, picking

    def ask(self, question: str) -> Answer:
        hits = self.search.search(question, self.CANDIDATES)
        picked = self._pick(question, hits)
        if not picked:
            return Answer(NOT_FOUND, (), Verdict.REFUSED)
        return check(
            {
                "answer": "\n".join(plain(hit.chunk.text) for hit in picked),
                "citations": [{"chunk_id": hit.chunk.id, "quote": hit.chunk.text} for hit in picked],
            },
            [hit.chunk for hit in hits],
        )

    def _pick(self, question: str, hits: list[Hit]) -> list[Hit]:
        if not hits or hits[0].score < self.search.min_score:
            return []
        picked = [hits[0]]
        for wanted, shown in KINDS:
            if wanted.search(question.casefold()) and not any(shown.search(h.chunk.text) for h in picked):
                same = [h for h in hits if h.chunk.document == hits[0].chunk.document and shown.search(h.chunk.text)]
                if not same:
                    return []
                picked.append(same[0])
        for hit in hits:
            if len(picked) >= self.picking.max_lines or hit.score < self.picking.nearly_as_good * hits[0].score:
                break
            if hit not in picked:
                picked.append(hit)
        return picked


def line_chunks(chunks: Iterable[Chunk]) -> list[Chunk]:
    """Each line on its own. Its section keeps the heading and the table header above it."""
    return [
        Chunk(f"{c.id}.{n}", c.document, c.title, " \u00b7 ".join(filter(None, [c.section, plain(header)])), line)
        for c in chunks
        for n, (line, header) in enumerate(split_lines(c.text), 1)
    ]


def split_lines(text: str) -> list[tuple[str, str]]:
    """Every line that can stand as an answer, with the table header above it, if any."""
    found, header, rows = [], "", text.split("\n")
    for number, raw in enumerate(rows):
        line = raw.strip()
        if not line.startswith("|"):
            header = ""
        if not line or line.startswith("#") or re.fullmatch(r"[|\s:-]+", line):
            continue
        if line.startswith("|") and number + 1 < len(rows) and re.fullmatch(r"\s*\|[|\s:-]+", rows[number + 1]):
            header = line
        elif len(line) <= LONGEST_LINE:
            found.append((line, header))
        else:
            found += [(s, "") for s in re.split(r"(?<=[.!?])\s+(?=[A-Z\"*])", line)]
    return found


def plain(quote: str) -> str:
    """The same words without the Markdown signs."""
    if quote.startswith("|"):
        cells = [c.strip() for c in quote.strip("|").split("|")]
        quote = " \u00b7 ".join(c for c in cells if c)
    quote = re.sub(r"^(?:[-*]|\d+\.)\s+", "", quote)
    return re.sub(r"(?<!\w)\*|\*(?!\w)|\*\*", "", quote).strip()
