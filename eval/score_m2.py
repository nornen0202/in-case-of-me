"""Independent scorer for M2, written by the person who wrote the answer key.

Use: python score_m2.py <key json> <results json> <binder folder> [id map json]

The lead wrote these rules before the test run, at 02:58 KST on 2026-12-27, outside this repository. The
run began at 03:03. This copy came in after it (`f305758`), so git cannot show that order. What git shows from
before the run is the SHA-256 of the answer key and, in docs/PROTOCOL.md, what is scored (`8d344a6`).

Rules
- Refused: no quotes.
- Question without an answer in the binder: a refusal is right (rightly_refused), anything else is answered_unanswerable.
- Question with an answer: a refusal is wrongly_refused.
  Otherwise it is correct only if every quote is in a binder document word for word,
  at least one quote comes from a gold document, and every required fact is found
  in the quotes (case-sensitive substring). Anything else is wrong.
- Also counted, not used for the verdict: answers whose sentence leaves out a required fact.
"""
import json
import os
import sys


def norm_ws(s):
    return " ".join(s.split())


def main():
    key_path, res_path, binder = sys.argv[1], sys.argv[2], sys.argv[3]
    idmap = json.load(open(sys.argv[4], encoding="utf-8")) if len(sys.argv) > 4 else None
    key = json.load(open(key_path, encoding="utf-8"))
    key = key if isinstance(key, list) else key["questions"]
    kb = {k["id"]: k for k in key}
    docs = {}
    for f in os.listdir(binder):
        if f.endswith(".md"):
            docs[f] = norm_ws(open(os.path.join(binder, f), encoding="utf-8").read())
    res = json.load(open(res_path, encoding="utf-8"))
    qs = res["questions"] if isinstance(res, dict) else res
    counts = dict(correct=0, wrong=0, wrongly_refused=0, rightly_refused=0, answered_unanswerable=0)
    extra = dict(answer_text_missing_fact=0, call_failed=0, not_usable=0)
    rows = []
    seen = set()
    for q in qs:
        qid = idmap[q["id"]] if idmap else q["id"]
        k = kb[qid]
        seen.add(qid)
        quotes = [norm_ws(x) for x in (q.get("quotes") or [])]
        refused = len(quotes) == 0
        if q.get("call_failed"):
            extra["call_failed"] += 1
        if q.get("not_usable"):
            extra["not_usable"] += 1
        if not k["answerable"]:
            r = "rightly_refused" if refused else "answered_unanswerable"
            why = ""
        elif refused:
            r, why = "wrongly_refused", ""
        else:
            verbatim = all(any(x in d for d in docs.values()) for x in quotes)
            gold = k.get("gold_documents") or []
            from_gold = any(any(x in docs[g] for g in gold if g in docs) for x in quotes)
            joined = " \n ".join(quotes)
            facts = k.get("required_facts") or []
            missing = [f for f in facts if f not in joined]
            ok = verbatim and from_gold and not missing
            r = "correct" if ok else "wrong"
            why = "" if ok else f"verbatim={verbatim} from_gold={from_gold} missing={missing}"
            if any(f not in (q.get("answered") or "") for f in facts):
                extra["answer_text_missing_fact"] += 1
        counts[r] += 1
        rows.append((qid, q["id"], r, why))
    for row in sorted(rows):
        print("  %-8s %-6s %-22s %s" % row)
    missing_ids = sorted(set(kb) - seen)
    print("counts:", counts)
    print("extra:", extra)
    print("asked:", len(qs), "key:", len(kb), "not asked:", missing_ids)
    if isinstance(res, dict) and "counts" in res:
        print("reported by worker:", res["counts"])


if __name__ == "__main__":
    main()
