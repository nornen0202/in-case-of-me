"""M2, binder questions: score one question set, or choose the refusal threshold on the tuning set.

    python -m eval.binder_questions tune --search pinecone --method lines --index --choose
    python -m eval.binder_questions PATH_TO_TEST_SET --search pinecone

Method D is run with --model VENDOR/NAME:free --max-calls N. --method and --min-score then say
which method answers when the model does not.

Scoring (docs/PROTOCOL.md, M2), with plain case-sensitive substring checks:

* answerable: "correct" if a gold document is cited and every required fact is in the answer
  or a quote, "wrong" if it was answered in any other way, "refused" if it was refused;
* not answerable: "refused" is right, anything else is a "wrong answer".
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from binder.answer import TOP_K, Answer, Verdict
from binder.documents import Chunk, split
from binder.extract import LineExtractor, Picking
from binder.methods import CHOSEN, METHODS, extractor, pinecone, searched_chunks
from binder.model import FreeModel, GiveUp, ModelAnswerer
from binder.search import Hit, Search, WordSearch
from binder.sources import LocalFolder
from eval.simulate import git_commit
from gateway.client import GatewaySettings, HttpGateway

ROOT = Path(__file__).parent.parent
SETS = {name: Path(__file__).parent / f"questions_{name}.json" for name in ("dev", "tune")}


class Found:
    """Search results that were fetched once, so that every threshold sees the same ones."""

    def __init__(self, name: str, hits: dict[str, list[Hit]], min_score: float) -> None:
        self.name, self.hits, self.min_score = name, hits, min_score

    def search(self, question: str, k: int) -> list[Hit]:
        return self.hits[question][:k]


def judge(question: dict, answer: Answer) -> str:
    if answer.verdict is not Verdict.ANSWERED:
        return "refused"
    if not question["answerable"]:
        return "wrong answer"
    shown = "\n".join([answer.text, *(c.quote for c in answer.citations)])
    cited = {c.document for c in answer.citations} & set(question["gold_documents"])
    return "correct" if cited and all(fact in shown for fact in question["required_facts"]) else "wrong"


def run(questions: list[dict], chunks: list[Chunk], found: Found, picking: Picking, method: str = "passages") -> list[dict]:
    return score(questions, extractor(method, found, chunks, ["Evelyn"], picking), found)


def score(questions: list[dict], answers, found: Found) -> list[dict]:
    rows = []
    for q in questions:
        try:
            answer = answers.ask(q["question"])
        except GiveUp as reason:
            print(f"stopped at {q['id']}: {reason}", file=sys.stderr)
            break
        hits = found.hits[q["question"]]
        rows.append({
            "id": q["id"], "answerable": q["answerable"], "result": judge(q, answer),
            "top_score": round(hits[0].score, 4) if hits else None,
            "cited": sorted({c.document for c in answer.citations}),
            "thrown_out_by_quote_check": answer.verdict is Verdict.QUOTE_REJECTED,
            "answered": answer.text, "quotes": [c.quote for c in answer.citations],
        })
        print(json.dumps(rows[-1]), file=sys.stderr, flush=True)  # kept even if the run is cut off
    return rows


def count(rows: list[dict]) -> dict[str, int]:
    seen = Counter((r["answerable"], r["result"]) for r in rows)
    return {
        "correct": seen[True, "correct"], "wrong": seen[True, "wrong"], "wrongly_refused": seen[True, "refused"],
        "rightly_refused": seen[False, "refused"], "answered_without_an_answer": seen[False, "wrong answer"],
        "thrown_out_by_quote_check": sum(r["thrown_out_by_quote_check"] for r in rows),
    }


def choose(
    questions: list[dict], chunks: list[Chunk], found: Found, picking: Picking, method: str = "passages"
) -> tuple[float | None, list[dict]]:
    """The threshold where nothing unanswerable is answered, with the fewest wrong refusals, or None.

    Candidates lie halfway between neighbouring top scores, so none sits on a question.
    If several are equally good, take the middle one.
    """
    tops = sorted({hits[0].score for hits in found.hits.values() if hits})
    candidates = [0.0, *((a + b) / 2 for a, b in zip(tops, tops[1:]))]
    table = []
    for candidate in candidates:
        found.min_score = candidate
        table.append({"min_score": round(candidate, 4), **count(run(questions, chunks, found, picking, method))})
    clean = [row for row in table if not row["answered_without_an_answer"]]
    if not clean:
        return None, table
    fewest = min(row["wrongly_refused"] for row in clean)
    best = [row["min_score"] for row in clean if row["wrongly_refused"] == fewest]
    return best[len(best) // 2], table


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("set", help="dev, tune, or a path")
    parser.add_argument("--search", choices=("pinecone", "words"), required=True)
    parser.add_argument("--method", choices=METHODS, help="default: the chosen one, see binder/methods.py")
    parser.add_argument("--index", action="store_true", help="send the passages or lines to Pinecone first")
    parser.add_argument("--choose", action="store_true", help="find the threshold (tuning set only)")
    parser.add_argument("--min-score", type=float, default=None, help="default: the chosen one")
    parser.add_argument("--model", help="method D: a model id ending in :free; --method is its fallback")
    parser.add_argument("--max-calls", type=int, help="default: two for each question")
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()
    if CHOSEN and not (args.method or args.model or args.choose or args.search == "words"):
        args.model = CHOSEN.with_model  # everything as frozen
    if args.choose and args.set != "tune":
        parser.error("the threshold is chosen on the tuning set only")

    questions = json.loads(SETS.get(args.set, Path(args.set)).read_text(encoding="utf-8"))["questions"]
    chunks = [c for d in LocalFolder(ROOT / "demo" / "binder").documents() for c in split(d)]
    method = args.method or (CHOSEN and CHOSEN.method)
    if not method:
        parser.error("no method has been chosen yet; pass --method")
    picking = CHOSEN.picking if CHOSEN else Picking()
    search: Search
    if args.search == "words":
        search = WordSearch(searched_chunks(method, chunks))
    else:
        search = pinecone(method, HttpGateway(GatewaySettings.from_env()), chunks, CHOSEN.min_score if CHOSEN else 0.0)
        if args.index:
            print(f"sent {search.index()} records", file=sys.stderr)
            time.sleep(15)  # new records take a few seconds to become searchable
    top_k = TOP_K if method == "passages" else LineExtractor.CANDIDATES
    found = Found(search.name, {q["question"]: search.search(q["question"], top_k) for q in questions}, 0.0)
    threshold = search.min_score if args.min_score is None else args.min_score
    table = None
    if args.choose:
        threshold, table = choose(questions, chunks, found, picking, method)
    found.min_score = threshold if threshold is not None else 0.0
    model, about_model = None, None
    if args.model:
        if args.search != "pinecone" or threshold is None:
            parser.error("--model needs --search pinecone and a threshold for its fallback")
        gateway = HttpGateway(GatewaySettings.from_env(), timeout=90)
        passages = pinecone("passages", gateway, chunks, 0.0)
        seen = Found(passages.name, {q["question"]: passages.search(q["question"], TOP_K) for q in questions}, 0.0)
        model = FreeModel(gateway, args.model, max_calls=args.max_calls or 2 * len(questions))
        fallback = extractor(method, found, chunks, ["Evelyn"], picking)
        # The rule for dropping the model belongs to the comparison. The test set runs to its end.
        asking = ModelAnswerer(seen, model, fallback, give_up_at=3 if args.set == "tune" else None)
        rows = score(questions, asking, seen)
        for row, question in zip(rows, questions):
            row["call_failed"] = asking.call_failed.get(question["question"])
            row["not_usable"] = asking.not_usable.get(question["question"])
        about_model = {
            "asked_for": model.model_id, "answered_by": sorted(model.answered_by), "calls": model.calls,
            "fallback": method, "fallbacks_after_failed_calls": len(asking.call_failed),
            "fallbacks_after_replies_that_could_not_be_used": len(asking.not_usable), "failures": model.failures,
        }
    else:
        rows = run(questions, chunks, found, picking, method)
    result = {
        "measurement": "M2 binder questions",
        "set": args.set if args.set in SETS else "test",
        "date": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "commit": git_commit(),
        "search": search.name, "method": method, "top_k": top_k,
        "model": about_model,
        "questions_asked": len(rows), "questions_in_set": len(questions),
        "min_score": threshold, "picking": asdict(picking),
        "counts": count(rows), "questions": rows,
        **({"thresholds_tried": table} if table else {}),
    }
    text = json.dumps(result, indent=2)
    if args.out:
        args.out.write_text(text + "\n", encoding="utf-8", newline="\n")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
