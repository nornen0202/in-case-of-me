"""The M2 scorer and how it chooses the threshold."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from binder.answer import NOT_FOUND, Answer, Citation, Verdict
from binder.documents import split
from binder.extract import Picking
from binder.search import Hit
from binder.sources import LocalFolder
from eval.binder_questions import Found, choose, count, judge, run

ROOT = Path(__file__).parent.parent
DOCUMENTS = LocalFolder(ROOT / "demo" / "binder").documents()
CHUNKS = [c for d in DOCUMENTS for c in split(d)]
WILL = next(c for c in CHUNKS if "original signed will" in c.text)
ASKED = {"id": "q", "question": "?", "answerable": True, "gold_documents": ["a.md"], "required_facts": ["Frost", "$12"]}


def answered(text, document="a.md"):
    return Answer(text, (Citation(f"{document}#1", document, "A", text),), Verdict.ANSWERED)


REFUSAL = Answer(NOT_FOUND, (), Verdict.REFUSED)


@pytest.mark.parametrize("answer, result", [
    (answered("Frost, $12"), "correct"),
    (answered("Frost"), "wrong"),
    (answered("frost, $12"), "wrong"),  # case counts
    (answered("Frost, $12", "b.md"), "wrong"),
    (REFUSAL, "refused"),
])
def test_answerable_questions(answer, result):
    assert judge(ASKED, answer) == result


def test_questions_without_an_answer():
    unanswerable = ASKED | {"answerable": False}
    assert judge(unanswerable, REFUSAL) == "refused"
    assert judge(unanswerable, answered("Frost, $12")) == "wrong answer"


def question(id, text, answerable):
    return {"id": id, "question": text, "answerable": answerable,
            "gold_documents": [WILL.document] if answerable else [],
            "required_facts": ["Alden & Frost"] if answerable else []}


def test_the_threshold_leaves_no_false_answer_and_refuses_as_little_as_possible():
    good, better, trap = (question(*q) for q in (
        ("1", "Where is the original will?", True), ("2", "Where is the original signed will?", True),
        ("3", "Is the original will in the vault valid?", False)))
    hits = {good["question"]: [Hit(WILL, 0.5)], better["question"]: [Hit(WILL, 0.7)], trap["question"]: [Hit(WILL, 0.4)]}
    found = Found("x", hits, 0.0)
    chosen, table = choose([good, better, trap], CHUNKS, found, Picking())
    assert chosen == pytest.approx(0.45) and len(table) == 3
    found.min_score = chosen
    assert count(run([good, better, trap], CHUNKS, found, Picking())) == {
        "correct": 2, "wrong": 0, "wrongly_refused": 0, "rightly_refused": 1,
        "answered_without_an_answer": 0, "thrown_out_by_quote_check": 0}
    hits[trap["question"]] = [Hit(WILL, 0.9)]
    assert choose([good, better, trap], CHUNKS, found, Picking())[0] is None


@pytest.mark.parametrize("name, answerable, not_answerable", [("dev", 8, 2), ("tune", 8, 4)])
def test_question_sets_match_the_binder(name, answerable, not_answerable):
    questions = json.loads((ROOT / "eval" / f"questions_{name}.json").read_text(encoding="utf-8"))["questions"]
    assert [sum(q["answerable"] is want for q in questions) for want in (True, False)] == [answerable, not_answerable]
    texts = {d.name: d.text for d in DOCUMENTS}
    for q in questions:
        gold = " ".join(texts[name] for name in q["gold_documents"])
        assert all(fact.lower() in gold.lower() for fact in q["required_facts"]), q["id"]


# --- What the page shows is what was measured ---

RECORDED = {  # button -> result file and number
    "life-insurance": ("m2-tune-d-model.json", "tune-02"), "late-fee": ("m2-test-raw.json", "q23"),
    "passwords": ("m2-test-raw.json", "q12"), "water": ("m2-test-raw.json", "q13"),
    "funeral": ("m2-test-raw.json", "q15"), "funeral-home": ("m2-test-raw.json", "q20"),
}
BUTTONS = json.loads((ROOT / "demo" / "answers.json").read_text(encoding="utf-8"))


def test_the_page_has_the_chosen_buttons_in_order():
    assert [b["id"] for b in BUTTONS] == list(RECORDED)


@pytest.mark.parametrize("button", BUTTONS, ids=lambda b: b["id"])
def test_a_prepared_answer_is_the_recorded_one_letter_by_letter(button):
    read = lambda path: json.loads((ROOT / "eval" / path).read_text(encoding="utf-8"))["questions"]
    file, number = RECORDED[button["id"]]
    record = next(r for r in read(f"results/{file}") if r["id"] == number)
    asked = record.get("question") or next(q["question"] for q in read("questions_tune.json") if q["id"] == number)
    assert (button["source"]["file"], button["source"]["question"]) == (f"eval/results/{file}", number)
    assert (button["question"], button["answer"]) == (asked, record["answered"])
    assert [c["quote"] for c in button["citations"]] == record["quotes"]
    assert [c["document"] for c in button["citations"]] == record["cited"]
    for cited in button["citations"]:
        assert cited["quote"] in (ROOT / "demo" / "binder" / cited["document"]).read_text(encoding="utf-8")
    assert (button["answer"] == NOT_FOUND) == (not button["citations"]) == (button["id"] == "funeral-home")


def test_the_leads_scorer_gives_the_reported_counts():
    done = subprocess.run(
        [sys.executable, "eval/score_m2.py", "eval/questions_test_key.json", "eval/results/m2-test-raw.json",
         "demo/binder", "eval/questions_test_idmap.json"], cwd=ROOT, capture_output=True, text=True, check=True)
    assert done.stdout == (ROOT / "eval" / "results" / "m2-test-scored.txt").read_text(encoding="utf-8")
    assert "'correct': 16, 'wrong': 1, 'wrongly_refused': 3, 'rightly_refused': 6, 'answered_unanswerable': 0" in done.stdout
