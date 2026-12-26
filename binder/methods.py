"""The ways to answer that are compared on the tuning set, and the one the app uses.

passages   search passages, pick lines by the words they share with the question
lines      search single lines
reranked   search single lines, then let Pinecone's hosted reranker order the best ones again
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import asdict, dataclass

from binder.documents import Chunk
from binder.extract import Extractor, LineExtractor, Picking, line_chunks
from binder.search import LINES_NAMESPACE, NAMESPACE, RERANKER, PineconeSearch, Search
from gateway.client import Gateway

METHODS = ("passages", "lines", "reranked")


@dataclass(frozen=True)
class Chosen:
    method: str
    min_score: float
    picking: Picking = Picking()


# Set after the comparison on the tuning set against the real index (docs/PROTOCOL.md, M2).
# None: not chosen yet, and the app uses the word search that runs in it.
CHOSEN: Chosen | None = None


def searched_chunks(method: str, chunks: list[Chunk]) -> list[Chunk]:
    return chunks if method == "passages" else line_chunks(chunks)


def pinecone(method: str, gateway: Gateway, chunks: list[Chunk], min_score: float, **options) -> PineconeSearch:
    return PineconeSearch(
        gateway,
        searched_chunks(method, chunks),
        min_score=min_score,
        namespace=NAMESPACE if method == "passages" else LINES_NAMESPACE,
        rerank=method == "reranked",
        **options,
    )


def extractor(
    method: str, search: Search, chunks: list[Chunk], people: Iterable[str] = (), picking: Picking = Picking()
) -> Extractor | LineExtractor:
    if method == "passages":
        return Extractor(search, chunks, people, picking)
    return LineExtractor(search, picking)


def version(chosen: Chosen, chunks: list[Chunk]) -> str:
    """Changes when the documents or the settings do, so that no old answer is shown for them."""
    content = [asdict(chosen), RERANKER, [asdict(c) for c in chunks]]
    return hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()[:16]
