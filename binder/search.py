"""Finds the passages of the binder that are closest to a question."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from binder.documents import Chunk
from binder.words import Weights, terms
from gateway.client import Gateway, GatewayError

INDEX = "icm-vault"
NAMESPACE = "demo-binder"
LINES_NAMESPACE = "demo-binder-lines"
MAX_BATCH = 96  # Pinecone's limit for records that it embeds itself
API_VERSION = {"X-Pinecone-Api-Version": "2025-10"}
# The free plan allows 500 requests a month and 60 a minute for this model (December 2026).
RERANKER = "bge-reranker-v2-m3"
RERANK_FROM = 40  # how many hits of the first search the reranker looks at
# No answer, too many requests, or the index is not reachable yet.
PASSING = {None, 429, 500, 502, 503, 504}


@dataclass(frozen=True)
class Hit:
    chunk: Chunk
    score: float


class Search(Protocol):
    name: str
    # Below this, the best passage is not about the question. It differs per search, because
    # their scores are not on one scale.
    min_score: float

    def search(self, question: str, k: int) -> list[Hit]:
        """Best first."""


class PineconeSearch:
    """Pinecone turns both the passages and the question into vectors, so no model runs here.

    A hit counts only by its id. The passage shown and quoted is the one read from the
    documents, never text that came back from the index.
    """

    name = "Pinecone"

    def __init__(
        self,
        gateway: Gateway,
        chunks: list[Chunk],
        *,
        min_score: float,
        namespace: str = NAMESPACE,
        rerank: bool = False,
        attempts: int = 3,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.gateway, self.min_score, self.attempts = gateway, min_score, attempts
        self.rerank = rerank
        self._chunks = {c.id: c for c in chunks}
        self._base = f"/indexes/{INDEX}/records/namespaces/{namespace}"
        self._sleep = sleep

    def index(self) -> int:
        """Send every passage. Running it again overwrites the same ids."""
        records = [{"_id": c.id, "text": f"{c.title}\n{c.section}\n{c.text}"} for c in self._chunks.values()]
        for start in range(0, len(records), MAX_BATCH):
            lines = "".join(json.dumps(r) + "\n" for r in records[start : start + MAX_BATCH])
            self._post("upsert", content=lines.encode(), headers={"Content-Type": "application/x-ndjson"})
        return len(records)

    def search(self, question: str, k: int) -> list[Hit]:
        body = {"query": {"inputs": {"text": question}, "top_k": k}, "fields": []}
        if self.rerank:
            body["query"]["top_k"], body["fields"] = max(k, RERANK_FROM), ["text"]
            body["rerank"] = {"model": RERANKER, "rank_fields": ["text"], "top_n": k}
        hits = self._post("search", json=body, headers={}).json()["result"]["hits"]
        known = [Hit(self._chunks[h["_id"]], float(h["_score"])) for h in hits if h["_id"] in self._chunks]
        return sorted(known, key=lambda h: -h.score)

    def _post(self, action: str, *, headers: dict, **body):
        for attempt in range(1, self.attempts + 1):
            try:
                return self.gateway.request(
                    "POST", "pinecone", f"{self._base}/{action}", headers=API_VERSION | headers, **body
                )
            except GatewayError as error:
                if error.status not in PASSING or attempt == self.attempts:
                    raise
                self._sleep(0.5 * 2 ** (attempt - 1))


class WordSearch:
    """Counts shared words. For running the app without a connector, and for tests."""

    name = "word match"
    min_score = 0.3

    def __init__(self, chunks: list[Chunk]) -> None:
        self._words = [(c, set(terms(f"{c.title} {c.section} {c.text}"))) for c in chunks]
        self._weights = Weights(f"{c.title} {c.text}" for c in chunks)

    def search(self, question: str, k: int) -> list[Hit]:
        asked = set(terms(question))
        hits = [Hit(c, self._weights.share(asked, words)) for c, words in self._words]
        return sorted((h for h in hits if h.score), key=lambda h: -h.score)[:k]
