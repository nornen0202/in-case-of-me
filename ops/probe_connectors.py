"""Runs inside the Sprite (standard library only) and tries each connector.

    python3 probe_connectors.py box | pinecone | deepgram
    python3 probe_connectors.py model PROVIDER MODEL

It asks the gateway which connections this Sprite may use, then makes a few small calls
and prints status, time and the first part of each reply. No key is involved: the gateway
adds it outside the Sprite. Paths marked "guess" are not documented for the gateway; the
point of trying them is to find out.
"""

import json
import sys
import time
import urllib.error
import urllib.request
import uuid

GATEWAY_LIST = "http://sprite.internal/v1/gateway/list"


def call(label, method, url, body=None, content_type="application/json", headers=None, show=300):
    data = json.dumps(body).encode() if isinstance(body, (dict, list)) else body
    request = urllib.request.Request(url, data=data, method=method, headers=dict(headers or {}))
    if data is not None:
        request.add_header("Content-Type", content_type)
    began = time.perf_counter()
    try:
        with urllib.request.urlopen(request, timeout=60) as reply:
            status, raw = reply.status, reply.read()
    except urllib.error.HTTPError as error:
        status, raw = error.code, error.read()
    except (urllib.error.URLError, TimeoutError) as error:
        status, raw = type(error).__name__, b""
    seconds = time.perf_counter() - began
    print(f"[{status}] {label}: {seconds:.2f}s, {len(raw)} bytes")
    if show:
        print("    " + raw[:show].decode("utf-8", "replace").replace("\n", " "))
    return status, raw


def parsed(raw):
    try:
        return json.loads(raw)
    except ValueError:
        return {}


def base_of(provider):
    _, raw = call("list connections", "GET", GATEWAY_LIST, show=0)
    for connection in parsed(raw).get("connections", []):
        if provider in json.dumps(connection).lower():
            print("    usage_snippet:", str(connection.get("usage_snippet"))[:400])
            return connection["gateway_base_url"].rstrip("/")
    sys.exit(f"{provider}: no connection this Sprite may use")


def box():
    base = base_of("box")
    call("list the root folder", "GET", f"{base}/2.0/folders/0/items?limit=5")
    name, edge = f"icm-probe-{uuid.uuid4().hex[:8]}.txt", uuid.uuid4().hex
    attributes = json.dumps({"name": name, "parent": {"id": "0"}})
    body = (
        f'--{edge}\r\nContent-Disposition: form-data; name="attributes"\r\n\r\n{attributes}\r\n'
        f'--{edge}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
        f"Content-Type: text/plain\r\n\r\nhello from the probe\r\n--{edge}--\r\n"
    ).encode()
    # Box takes uploads on another host (upload.box.com), so the gateway may not reach it.
    for path in ("/api/2.0/files/content", "/2.0/files/content"):
        status, raw = call(f"upload (guess: {path})", "POST", base + path, body, f"multipart/form-data; boundary={edge}")
        if status == 201:
            file_id = parsed(raw)["entries"][0]["id"]
            call("download it", "GET", f"{base}/2.0/files/{file_id}/content")
            call("delete it", "DELETE", f"{base}/2.0/files/{file_id}")
            break


def pinecone():
    base, version = base_of("pinecone"), {"X-Pinecone-Api-Version": "2025-10"}
    _, raw = call("list indexes", "GET", f"{base}/indexes", headers=version, show=600)
    indexes = parsed(raw).get("indexes") or []
    if not indexes:
        spec = {"name": "icm-vault", "cloud": "aws", "region": "us-east-1",
                "embed": {"model": "llama-text-embed-v2", "field_map": {"text": "text"}}}
        status, raw = call("create an index that embeds text", "POST", f"{base}/indexes/create-for-model", spec, headers=version, show=1500)
        if status not in (200, 201):
            return
        indexes = [parsed(raw)]
        time.sleep(15)
    index = next((i for i in indexes if i.get("name") == "icm-vault"), indexes[0])
    print("    index:", index.get("name"), "| embeds text:", bool(index.get("embed")))
    record = json.dumps({"_id": "probe-1", "text": "The spare key is in the blue envelope."}).encode() + b"\n"
    query = {"query": {"inputs": {"text": "Where is the key?"}, "top_k": 1}}
    # Data calls normally go to the index's own host, which the gateway may not forward.
    for path in ("", f"/{index.get('host')}"):
        status, _ = call(f"add text (guess: base{path and ' + index host'})", "POST",
                         f"{base}{path}/records/namespaces/icm-probe/upsert", record, "application/x-ndjson", version)
        if status in (200, 201):
            time.sleep(10)
            call("search it", "POST", f"{base}{path}/records/namespaces/icm-probe/search", query, headers=version)
            call("remove it", "POST", f"{base}{path}/vectors/delete", {"ids": ["probe-1"], "namespace": "icm-probe"}, headers=version)
            break


def deepgram():
    base = base_of("deepgram")
    status, audio = call("speak", "POST", f"{base}/v1/speak?model=aura-2-thalia-en",
                         {"text": "Where is the original will?"}, show=0)
    if status == 200:
        call("listen to it", "POST", f"{base}/v1/listen?model=nova-3", audio, "audio/mpeg", show=600)


def model(provider, name):
    base = base_of(provider)
    call("one short call", "POST", f"{base}/chat/completions",
         {"model": name, "max_tokens": 50, "messages": [{"role": "user", "content": "Reply with the word ready."}]}, show=800)


if __name__ == "__main__":
    probes = {"box": box, "pinecone": pinecone, "deepgram": deepgram, "model": model}
    if len(sys.argv) < 2 or sys.argv[1] not in probes:
        sys.exit(__doc__)
    probes[sys.argv[1]](*sys.argv[2:])
