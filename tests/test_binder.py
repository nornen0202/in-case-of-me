import io
import json
import re
from pathlib import Path

import pytest
from pypdf import PdfWriter

from binder.answer import NOT_FOUND, Verdict, ask, check, quote_is_in
from binder.documents import MAX_CHUNK_CHARS, Document, read_document, read_folder, split

ROOT = Path(__file__).parent.parent
BINDER = ROOT / "demo" / "binder"
DOCUMENTS = read_folder(BINDER)
CHUNKS = [chunk for document in DOCUMENTS for chunk in split(document)]
WILL = next(c for c in CHUNKS if c.document.startswith("09") and "original signed will" in c.text)


class WordOverlap:
    """A stand-in for vector search."""

    def search(self, question, k):
        words = set(re.findall(r"\w+", question.lower()))
        score = lambda c: len(words & set(re.findall(r"\w+", c.text.lower())))
        return [c for c in sorted(CHUNKS, key=score, reverse=True) if score(c)][:k]


class Scripted:
    model_id = "scripted"

    def __init__(self, proposal):
        self.proposal = proposal

    def propose(self, question, chunks):
        return self.proposal


def answer(quote, chunk_id=WILL.id):
    return {"answer": "At Alden & Frost.", "citations": [{"chunk_id": chunk_id, "quote": quote}]}


def test_a_real_quote_is_accepted_whatever_its_spacing_and_case():
    result = ask("Where is the original will?", WordOverlap(), Scripted(answer("ORIGINAL signed\n  will")))
    assert result.verdict is Verdict.ANSWERED
    assert result.citations[0].document == "09-will-and-legal-papers.md"


@pytest.mark.parametrize(
    "proposal",
    [
        answer("The will is at the bank."),
        answer("original signed will", chunk_id="nowhere#1"),
        answer(""),
        answer("the"),
        {"answer": "At the bank.", "citations": []},
        {"answer": "At the bank."},
        {"answer": "", "citations": [{"chunk_id": WILL.id, "quote": "original signed will"}]},
        {"answer": "x", "citations": ["original signed will"]},
        {"answer": "x", "citations": [
            {"chunk_id": WILL.id, "quote": "original signed will"},
            {"chunk_id": WILL.id, "quote": "and something made up"}]},
        "not json",
        None,
    ],
)
def test_anything_unproven_becomes_not_found(proposal):
    result = check(proposal, [WILL])
    assert (result.text, result.citations, result.verdict) == (NOT_FOUND, (), Verdict.QUOTE_REJECTED)


def test_a_refusal_is_counted_apart_from_a_failed_check():
    assert check({"refusal": True}, [WILL]).verdict is Verdict.REFUSED
    assert ask("zzz", WordOverlap(), Scripted({})).verdict is Verdict.REFUSED


def test_a_changed_number_is_not_a_quote():
    assert quote_is_in("Box number:** 214", next(c for c in CHUNKS if "214" in c.text).text)
    assert not quote_is_in("Box number:** 215", next(c for c in CHUNKS if "214" in c.text).text)


def test_chunks_have_unique_ids_and_lose_no_text():
    assert len({c.id for c in CHUNKS}) == len(CHUNKS)
    assert max(len(c.text) for c in CHUNKS) <= MAX_CHUNK_CHARS * 1.5
    squash = lambda s: re.sub(r"\s+", "", s)
    for document in DOCUMENTS:
        joined = squash("".join(c.text for c in split(document)))
        lost = squash(document.text).replace(joined, "")
        assert len(lost) < 200  # at most a bare title


def test_long_sections_are_cut_between_paragraphs():
    text = "# T\n\n" + "\n\n".join(f"Paragraph {i}. " + "word " * 60 for i in range(12))
    parts = split(Document("t.md", "T", text))
    assert len(parts) > 1 and all("Paragraph" in p.text for p in parts)


def test_reads_pdf_and_refuses_unknown_types():
    writer, buffer = PdfWriter(), io.BytesIO()
    writer.add_blank_page(100, 100)
    writer.write(buffer)
    assert read_document("scan.pdf", buffer.getvalue()).title == "scan"
    with pytest.raises(ValueError):
        read_document("photo.jpg", b"")


# --- The fictional binder and the dev questions ---


def test_binder_has_only_made_up_contact_details():
    assert 12 <= len(DOCUMENTS) <= 15
    for document in DOCUMENTS:
        for number in re.findall(r"\b\d{3}-\d{3}-\d{4}\b", document.text):
            assert re.fullmatch(r"\d{3}-555-01\d\d", number), f"{number} in {document.name}"
        assert not re.search(r"(?i)password\s*[:=]|\bpin\s*[:=]|\b\d{3}-\d{2}-\d{4}\b", document.text)


def test_dev_questions_match_the_binder():
    questions = json.loads((ROOT / "eval" / "questions_dev.json").read_text(encoding="utf-8"))["questions"]
    texts = {d.name: d.text.lower() for d in DOCUMENTS}
    assert len(questions) == 10
    for q in questions:
        assert bool(q["gold_documents"]) == bool(q["required_facts"]) == q["answerable"]
        gold = " ".join(texts[name] for name in q["gold_documents"])
        for fact in q["required_facts"]:
            assert fact.lower() in gold, (q["id"], fact)
