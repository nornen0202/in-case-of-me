"""Copies the recorded answers for the buttons of the try-it page into demo/answers.json.

    python -m ops.prepare_answers

The questions, answers and quotes are taken as they stand in the M2 result files, so a visitor
reads exactly what was measured (docs/PROTOCOL.md, M2). Nothing is asked again here.
"""

import json
from pathlib import Path

ROOT = Path(__file__).parent.parent
OUT = ROOT / "demo" / "answers.json"
TUNING, TEST = "m2-tune-d-model.json", "m2-test-raw.json"
# In the order of the page. The binder has no answer to the last one, on purpose.
BUTTONS = {
    "life-insurance": (TUNING, "tune-02"),
    "late-fee": (TEST, "q23"),
    "passwords": (TEST, "q12"),
    "water": (TEST, "q13"),
    "funeral": (TEST, "q15"),
    "funeral-home": (TEST, "q20"),
}


def read(path: str) -> dict:
    return json.loads((ROOT / "eval" / path).read_text(encoding="utf-8"))


def main() -> None:
    tuning_questions = {q["id"]: q["question"] for q in read("questions_tune.json")["questions"]}
    buttons = []
    for id, (file, number) in BUTTONS.items():
        result = read(f"results/{file}")
        record = next(q for q in result["questions"] if q["id"] == number)
        if record["call_failed"] or record["not_usable"]:
            raise SystemExit(f"{number} was not answered by the model")
        # Every chosen answer has one quote from one document, or none.
        citations = [{"document": d, "quote": q} for d, q in zip(record["cited"], record["quotes"], strict=True)]
        buttons.append({
            "id": id,
            "question": record.get("question") or tuning_questions[number],
            "answer": record["answered"],
            "citations": citations,
            "written_by": result["model"]["asked_for"],
            "source": {"file": f"eval/results/{file}", "question": number, "code": result["commit"]},
        })
    OUT.write_text(json.dumps(buttons, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
