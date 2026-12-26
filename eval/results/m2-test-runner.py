"""Asks the test questions once each with the frozen settings and keeps the raw results. No scoring.

Started again, it goes on after the last question that was asked. It starts no new question after
SECONDS, so that one stretch stays short.
"""
import json, sys, time, hashlib
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
sys.path.insert(0, ".")
from binder.answer import TOP_K, Verdict
from binder.documents import split
from binder.methods import CHOSEN, extractor, pinecone
from binder.model import FreeModel, ModelAnswerer
from binder.sources import LocalFolder
from eval.simulate import git_commit
from gateway.client import GatewaySettings, HttpGateway

SECONDS = 200
questions = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
out = Path(sys.argv[2])
gateway = HttpGateway(GatewaySettings.from_env(), timeout=90)
chunks = [c for d in LocalFolder(Path("demo/binder")).documents() for c in split(d)]
allowance = lambda: gateway.request("GET", "openrouter", "/v1/key").json()["data"]["free_model_daily_requests"]
now = lambda: datetime.now(timezone.utc).isoformat(timespec="seconds")

if out.exists():
    result = json.loads(out.read_text(encoding="utf-8"))
else:
    before = allowance()
    print("allowance before", before, flush=True)
    if before["remaining"] < 30:
        raise SystemExit("fewer than 30 calls remain: not started")
    result = {"measurement": "M2 binder questions, raw", "set": "test", "date": now(), "commit": git_commit(),
              "runner_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
              "search": "Pinecone", "method": CHOSEN.method, "top_k": TOP_K, "min_score": CHOSEN.min_score,
              "picking": asdict(CHOSEN.picking), "allowance_before": before, "parts": [],
              "model": {"asked_for": CHOSEN.with_model, "calls": 0, "failures": []}, "questions": []}
save = lambda: out.write_text(json.dumps(result, indent=2), encoding="utf-8")

class Seen:
    """Remembers the last hits, to record the best score."""
    def __init__(self, search): self.search_, self.hits, self.min_score = search, [], search.min_score
    def search(self, q, k): self.hits = self.search_.search(q, k); return self.hits

passages = Seen(pinecone("passages", gateway, chunks, 0.0))
fallback = extractor(CHOSEN.method, pinecone(CHOSEN.method, gateway, chunks, CHOSEN.min_score), chunks, ["Evelyn"], CHOSEN.picking)
began, part = time.monotonic(), {"began": now()}
result["parts"].append(part)
asked = {r["id"] for r in result["questions"]}
for q in questions:
    if q["id"] in asked: continue
    last = result["questions"][-3:]
    if len(last) == 3 and all(r["call_failed"] for r in last):
        print("STOPPED: three failed questions in a row", flush=True); break
    if time.monotonic() - began > SECONDS:
        print("PAUSED", flush=True); break
    model = FreeModel(gateway, CHOSEN.with_model, max_calls=2)
    model._sleep(3.5) if result["questions"] else None  # the pause between calls, as in one FreeModel
    asking = ModelAnswerer(passages, model, fallback)
    t = time.monotonic(); answer = asking.ask(q["question"])
    failed, unusable = asking.call_failed.get(q["question"]), asking.not_usable.get(q["question"])
    result["questions"].append({
        "id": q["id"], "question": q["question"], "answered": answer.text, "quotes": [c.quote for c in answer.citations],
        "cited": sorted({c.document for c in answer.citations}),
        "top_score": round(passages.hits[0].score, 4) if passages.hits else None,
        "refused": answer.verdict is not Verdict.ANSWERED, "answered_by": "C (fallback)" if failed or unusable else "D",
        "call_failed": failed, "not_usable": unusable, "model": sorted(model.answered_by), "calls": model.calls,
        "seconds": round(time.monotonic() - t, 1)})
    result["model"]["calls"] += model.calls
    result["model"]["failures"] += [{"id": q["id"], **f} for f in model.failures]
    save(); print(json.dumps(result["questions"][-1]), flush=True)
else:
    print("DONE", flush=True)
part["ended"] = now(); result["allowance_after"] = allowance(); save()
print("allowance after", result["allowance_after"], "calls", result["model"]["calls"], flush=True)
