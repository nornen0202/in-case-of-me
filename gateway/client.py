"""Calls outside services through the Sprites connector gateway.

The gateway attaches the service credential outside the Sprite, so this code never has
one. The address and the ids of the connections are settings, named in `.env.example`.
"""

from __future__ import annotations

import os
import queue
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import quote

import httpx

URL_TEMPLATE_VARIABLE = "ICM_GATEWAY_URL_TEMPLATE"
CONNECTION_PREFIX = "ICM_CONNECTION_"  # ICM_CONNECTION_BOX=<connection id>
_FORBIDDEN_HEADERS = {"authorization", "x-api-key", "api-key", "cookie"}


class GatewayError(RuntimeError):
    """A call failed. The message has no response body, which could hold private text."""

    def __init__(
        self, provider: str, message: str, status: int | None = None, response: httpx.Response | None = None
    ) -> None:
        super().__init__(f"{provider}: {message}")
        self.provider = provider
        self.status = status
        self.response = response  # for code that knows which fields are safe to keep


class GatewayNotConfigured(GatewayError):
    pass


@dataclass(frozen=True)
class GatewaySettings:
    url_template: str
    connections: Mapping[str, str] = field(default_factory=dict)

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> GatewaySettings:
        connections = {
            name.removeprefix(CONNECTION_PREFIX).lower(): value
            for name, value in env.items()
            if name.startswith(CONNECTION_PREFIX) and value
        }
        return cls(env.get(URL_TEMPLATE_VARIABLE, ""), connections)

    def url(self, provider: str, path: str) -> str:
        if not self.url_template:
            raise GatewayNotConfigured(provider, f"{URL_TEMPLATE_VARIABLE} is not set")
        connection_id = self.connections.get(provider)
        if not connection_id:
            raise GatewayNotConfigured(provider, f"{CONNECTION_PREFIX}{provider.upper()} is not set")
        return self.url_template.format(
            provider=quote(provider, safe=""),
            connection_id=quote(connection_id, safe=""),
            path=path.lstrip("/"),
        )


class Gateway(Protocol):
    def request(
        self,
        method: str,
        provider: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Any = None,
        content: bytes | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> httpx.Response: ...


class HttpGateway:
    def __init__(
        self,
        settings: GatewaySettings,
        *,
        timeout: float = 30.0,
        whole_call: float | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        """`timeout` is for each step on the network, such as one read. `whole_call` is for all of
        them together: a reply that trickles in can take far longer than `timeout`.
        """
        self.settings = settings
        self._whole_call = whole_call
        # Box answers downloads with a redirect to a signed address, so follow redirects.
        self._http = httpx.Client(timeout=timeout, transport=transport, follow_redirects=True)

    def request(self, method, provider, path, *, params=None, json=None, content=None, headers=None):
        headers = dict(headers or {})
        carried = _FORBIDDEN_HEADERS & {name.lower() for name in headers}
        if carried:
            raise ValueError(f"credentials belong in the connector, not in the request: {sorted(carried)}")
        url = self.settings.url(provider, path)
        options = dict(params=params, json=json, content=content, headers=headers)
        try:
            if self._whole_call is None:
                response = self._http.request(method, url, **options)
            else:
                response = self._in_time(method, url, options)
        except httpx.HTTPError as error:
            raise GatewayError(provider, type(error).__name__) from None
        if response.is_error:
            raise GatewayError(provider, f"HTTP {response.status_code}", response.status_code, response)
        return response

    def _in_time(self, method: str, url: str, options: dict[str, Any]) -> httpx.Response:
        """In a thread, because nothing else ends a call that is still receiving something."""
        ends, done = time.monotonic() + self._whole_call, queue.SimpleQueue()

        def not_too_late(event: str, _info: Any) -> None:
            # Nobody waits any more, so what was not sent yet must not go out later.
            if event.endswith("send_request_headers.started") and time.monotonic() > ends:
                raise httpx.WriteTimeout("too late to send")

        def call() -> None:
            try:
                done.put(self._http.request(method, url, extensions={"trace": not_too_late}, **options))
            except BaseException as error:
                done.put(error)

        threading.Thread(target=call, daemon=True).start()
        try:
            reply = done.get(timeout=self._whole_call)
        except queue.Empty:
            raise httpx.ReadTimeout("the whole call took too long") from None
        if isinstance(reply, BaseException):
            raise reply
        return reply


@dataclass
class FakeGateway:
    """For tests: answers from a table and remembers what was asked."""

    replies: dict[tuple[str, str, str], Any] = field(default_factory=dict)
    calls: list[dict[str, Any]] = field(default_factory=list)

    def request(self, method, provider, path, *, params=None, json=None, content=None, headers=None):
        self.calls.append(
            {"method": method, "provider": provider, "path": path, "params": params, "json": json, "content": content}
        )
        reply = self.replies.get((method, provider, path))
        if reply is None:
            raise GatewayError(provider, "HTTP 404", 404)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, httpx.Response):
            return reply
        return httpx.Response(200, json=reply)
