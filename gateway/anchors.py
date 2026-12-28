"""Keeps the end of the ledger in Pinecone (core/anchor.py says what for).

One record per household in a namespace of its own, read and written by its id. The numbers
that make up a vector mean nothing here; the anchor is in the metadata. A read by id may lag
a write by up to a second or so, and then shows the value before it (V9).
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict
from typing import Any

from core.anchor import Anchor, AnchorUnavailable
from gateway.client import Gateway, GatewayError, GatewaySettings, HttpGateway

INDEX = "icm-vault"
NAMESPACE = "ledger-anchor"
DIMENSION = 1024
API_VERSION = {"X-Pinecone-Api-Version": "2025-10"}
# One call, however slowly its reply comes in. The database's write lock is held meanwhile, and SQLite lets others wait 30 seconds.
CALL_SECONDS = 1.5
PATIENCE_SECONDS = 6.0
# After a long sleep the gateway answered 502 for Pinecone for about 15 seconds (V9).
WAKE_SECONDS = 30.0


class PineconeAnchors:
    def __init__(
        self, gateway: Gateway, *, sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """`gateway` has to give up after CALL_SECONDS by itself."""
        self._gateway, self._sleep, self._clock = gateway, sleep, clock
        self._limit = threading.local()
        self._waking = threading.Lock()

    @classmethod
    def from_env(cls) -> PineconeAnchors | None:
        """None where no Pinecone connection is set up."""
        settings = GatewaySettings.from_env()
        if not (settings.url_template and settings.connections.get("pinecone")):
            return None
        return cls(HttpGateway(settings, timeout=CALL_SECONDS, whole_call=CALL_SECONDS))

    @contextmanager
    def within(self, seconds: float) -> Iterator[None]:
        """All calls of this thread inside the block share this much time, retries included."""
        self._limit.ends = self._clock() + seconds
        try:
            yield
        finally:
            del self._limit.ends

    def wake_up(self, household_id: str, seconds: float = WAKE_SECONDS) -> bool:
        """Wait until the connection answers, or give up. For moments when no lock is held.

        True if it answered. False also if someone else is waiting for it already.
        """
        if not self._waking.acquire(blocking=False):
            return False
        try:
            with self.within(seconds):
                self.read(household_id)
            return True
        except AnchorUnavailable:
            return False
        finally:
            self._waking.release()

    def read(self, household_id: str) -> Anchor | None:
        reply = self._call("GET", "fetch", params={"ids": household_id, "namespace": NAMESPACE})
        try:
            record = reply.json()["vectors"].get(household_id)
            if record is None:
                return None
            kept = record["metadata"]
            return Anchor(int(kept["epoch"]), int(kept["seq"]), kept["hash"], kept["phase"], kept["at"])
        except (ValueError, KeyError, TypeError, AttributeError):
            raise AnchorUnavailable("the reply cannot be read") from None

    def write(self, household_id: str, anchor: Anchor) -> None:
        record = {"id": household_id, "values": [1.0] + [0.0] * (DIMENSION - 1), "metadata": asdict(anchor)}
        self._call("POST", "upsert", json={"namespace": NAMESPACE, "vectors": [record]})

    def _call(self, method: str, action: str, **body: Any):
        ends = getattr(self._limit, "ends", None) or self._clock() + PATIENCE_SECONDS
        failure = "no time left"
        while self._clock() + CALL_SECONDS <= ends:
            try:
                return self._gateway.request(
                    method, "pinecone", f"/indexes/{INDEX}/vectors/{action}", headers=API_VERSION, **body
                )
            except GatewayError as error:
                failure = str(error)
                if error.status is not None and error.status < 500 and error.status not in (408, 429):
                    break  # it will not get better in a few seconds
                self._sleep(0.2)
        raise AnchorUnavailable(failure)
