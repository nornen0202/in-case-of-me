import socket
import threading
import time

import httpx
import pytest

from core.anchor import AnchorUnavailable
from gateway.anchors import PineconeAnchors
from gateway.client import FakeGateway, GatewayError, GatewayNotConfigured, GatewaySettings, HttpGateway

SETTINGS = GatewaySettings("http://gw.test/{provider}/{connection_id}/{path}", {"box": "conn_1"})


def gateway(handler):
    return HttpGateway(SETTINGS, transport=httpx.MockTransport(handler))


def test_builds_the_address_from_settings_and_sends_no_credential():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"ok": True})

    reply = gateway(handler).request("GET", "box", "/2.0/folders/0/items", params={"limit": 5})
    assert reply.json() == {"ok": True}
    assert str(seen[0].url) == "http://gw.test/box/conn_1/2.0/folders/0/items?limit=5"
    assert "authorization" not in seen[0].headers


@pytest.mark.parametrize("name", ["Authorization", "X-API-Key", "api-key"])
def test_refuses_to_carry_a_key(name):
    with pytest.raises(ValueError, match="connector"):
        gateway(lambda r: httpx.Response(200)).request("GET", "box", "x", headers={name: "secret"})


def test_settings_come_from_the_environment():
    settings = GatewaySettings.from_env(
        {"ICM_GATEWAY_URL_TEMPLATE": "http://g/{provider}/{connection_id}/{path}",
         "ICM_CONNECTION_BOX": "c1", "ICM_CONNECTION_PINECONE": "", "PATH": "x"}
    )
    assert settings.connections == {"box": "c1"}
    with pytest.raises(GatewayNotConfigured, match="ICM_CONNECTION_PINECONE"):
        settings.url("pinecone", "/query")
    with pytest.raises(GatewayNotConfigured, match="ICM_GATEWAY_URL_TEMPLATE"):
        GatewaySettings.from_env({}).url("box", "/")


def test_errors_carry_the_status_but_not_the_body():
    with pytest.raises(GatewayError) as caught:
        gateway(lambda r: httpx.Response(403, text="private detail")).request("GET", "box", "x")
    assert caught.value.status == 403 and "private detail" not in str(caught.value)

    def broken(request):
        raise httpx.ConnectError("http://secret-host/")

    with pytest.raises(GatewayError, match="box: ConnectError"):
        gateway(broken).request("GET", "box", "x")


def test_fake_gateway_records_calls():
    fake = FakeGateway({("GET", "box", "/items"): {"entries": []}})
    assert fake.request("GET", "box", "/items").json() == {"entries": []}
    assert fake.calls[0]["provider"] == "box"
    with pytest.raises(GatewayError):
        fake.request("GET", "box", "/other")


# --- A reply that trickles in ---


@pytest.fixture
def trickling():
    """A server that sends one byte every 0.3 seconds, which no limit on a single read ever ends."""
    replies = {"headers": b"HTTP/1.1 200 OK\r\nX-Slow: " + b"x" * 200,
               "body": b"HTTP/1.1 200 OK\r\nContent-Length: 200\r\n\r\n" + b" " * 200}
    stop, server = threading.Event(), socket.create_server(("127.0.0.1", 0))

    def serve(connection, slow):
        with connection:
            connection.recv(65536)
            start = 0 if slow == "headers" else replies[slow].index(b"\r\n\r\n") + 4
            try:
                connection.sendall(replies[slow][:start])
                for n in range(start, len(replies[slow])):
                    if stop.wait(0.3):
                        return
                    connection.sendall(replies[slow][n:n + 1])
            except OSError:
                pass

    def accept(slow):
        while not stop.is_set():
            try:
                threading.Thread(target=serve, args=(server.accept()[0], slow), daemon=True).start()
            except OSError:
                return

    def start(slow):
        threading.Thread(target=accept, args=(slow,), daemon=True).start()
        return f"http://127.0.0.1:{server.getsockname()[1]}/{{provider}}/{{connection_id}}/{{path}}"

    yield start
    stop.set()
    server.close()


@pytest.mark.parametrize("slow", ["headers", "body"])
def test_the_limit_for_the_anchor_holds_for_a_reply_that_trickles_in(trickling, monkeypatch, slow):
    monkeypatch.setenv("ICM_GATEWAY_URL_TEMPLATE", trickling(slow))
    monkeypatch.setenv("ICM_CONNECTION_PINECONE", "example-a")
    anchors = PineconeAnchors.from_env()
    took = []
    while not took or (min(took) >= 2.5 and len(took) < 3):  # a busy computer gets another chance
        began = time.monotonic()
        with anchors.within(2), pytest.raises(AnchorUnavailable):
            anchors.read("h")
        took.append(time.monotonic() - began)
    assert min(took) < 2.5


def test_a_call_that_nobody_waits_for_any_more_is_not_sent_later():
    sent, waited = [], threading.Event()

    class SlowToConnect(httpx.BaseTransport):
        def handle_request(self, request):
            assert waited.wait(20)
            request.extensions["trace"]("http11.send_request_headers.started", {})
            sent.append(request)
            return httpx.Response(200)

    ended = threading.Event()
    slow = HttpGateway(SETTINGS, whole_call=0.05, transport=SlowToConnect())
    real = slow._http.request

    def request(*args, **options):
        try:
            return real(*args, **options)
        finally:
            ended.set()

    slow._http.request = request
    with pytest.raises(GatewayError, match="ReadTimeout"):
        slow.request("POST", "box", "x")
    waited.set()
    assert ended.wait(20) and sent == []


def test_a_call_with_a_limit_passes_on_replies_and_errors():
    limited = lambda handler: HttpGateway(SETTINGS, whole_call=20, transport=httpx.MockTransport(handler))
    assert limited(lambda r: httpx.Response(200, json=[1])).request("GET", "box", "x").json() == [1]
    with pytest.raises(GatewayError, match="HTTP 503"):
        limited(lambda r: httpx.Response(503)).request("GET", "box", "x")

    def refuse(request):
        raise httpx.ConnectError("no", request=request)

    with pytest.raises(GatewayError, match="ConnectError"):
        limited(refuse).request("GET", "box", "x")
