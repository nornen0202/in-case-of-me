import httpx
import pytest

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
