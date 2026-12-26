"""The ways to answer that are compared on the tuning set, and the one the app uses.

passages   search passages, pick lines by the words they share with the question
lines      search single lines
reranked   search single lines, then let Pinecone's hosted reranker order the best ones again

On top of one of these, a free model can write the answer (binder/model.py, method D).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import asdict, dataclass

from binder.documents import Chunk
from binder.extract import Extractor, LineExtractor, Picking, line_chunks
from binder.model import INSTRUCTIONS, SEED
from binder.search import LINES_NAMESPACE, NAMESPACE, RERANKER, PineconeSearch, Search
from gateway.client import Gateway

METHODS = ("passages", "lines", "reranked")


@dataclass(frozen=True)
class Chosen:
    method: str
    min_score: float
    picking: Picking = Picking()
    # The model that writes the answers. The method above is then its fallback.
    with_model: str | None = None


# Chosen on the tuning set against the real index on 2026-12-27 (docs/PROTOCOL.md, M2, and
# eval/results/m2-tune-*.json). Not changed after the test set has been seen.
CHOSEN: Chosen | None = Chosen("reranked", 0.1112, with_model="nvidia/nemotron-3.5-super-vl:free")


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
    content = [asdict(chosen), RERANKER, INSTRUCTIONS, SEED, [asdict(c) for c in chunks]]
    return hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()[:16]
