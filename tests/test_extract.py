"""Search through a pretend connector, answers made of the binder's own lines, refusals."""

import json
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from binder.answer import NOT_FOUND, Verdict, quote_is_in
from binder.desk import Desk
from binder.documents import split
from binder.extract import Extractor, LineExtractor, line_chunks, plain, split_lines
from binder.methods import Chosen, pinecone
from binder.model import FreeModel
from binder.search import RERANKER, Hit, PineconeSearch, WordSearch
from binder.sources import BoxFolder, LocalFolder
from demo.questions import QUESTIONS
from gateway.client import FakeGateway, GatewayError, GatewaySettings, HttpGateway
from test_model import Pretend as PretendModel

ROOT = Path(__file__).parent.parent
CHUNKS = [c for d in LocalFolder(ROOT / "demo" / "binder").documents() for c in split(d)]
BY_ID = {c.id: c for c in CHUNKS}
DEV = json.loads((ROOT / "eval" / "questions_dev.json").read_text(encoding="utf-8"))["questions"]
WORDS = WordSearch(CHUNKS)
EXTRACTOR = Extractor(WORDS, CHUNKS, ["Evelyn"])
LINES = line_chunks(CHUNKS)
LINE_WORDS = WordSearch(LINES)


class PretendPinecone:
    """Behind the real HTTP client: takes records in, and finds them again by shared words."""

    def __init__(self, *failures):
        self.failures, self.requests, self.records, self.extra = list(failures), [], {}, []
        self.waits = []

    def __call__(self, request):
        self.requests.append(request)
        if self.failures:
            failure = self.failures.pop(0)
            if isinstance(failure, Exception):
                raise failure
            return httpx.Response(failure, text="private detail")
        if request.url.path.endswith("/upsert"):
            for line in request.content.decode().splitlines():
                record = json.loads(line)
                self.records[record["_id"]] = record["text"]
            return httpx.Response(201)
        query = json.loads(request.content)["query"]
        words = LINE_WORDS if "lines" in request.url.path else WORDS
        found = [h for h in words.search(query["inputs"]["text"], query["top_k"]) if h.chunk.id in self.records]
        found = found[: json.loads(request.content).get("rerank", {}).get("top_n")]
        hits = [{"_id": h.chunk.id, "_score": h.score, "fields": {}} for h in found]
        return httpx.Response(200, json={"result": {"hits": self.extra + hits}, "usage": {}})

    def gateway(self):
        settings = GatewaySettings("http://gw.test/{provider}/{connection_id}/{path}", {"pinecone": "c1"})
        return HttpGateway(settings, transport=httpx.MockTransport(self))

    def search(self, **options):
        return PineconeSearch(self.gateway(), CHUNKS, min_score=0.3, sleep=self.waits.append, **options)


# --- Search ---


def test_every_passage_is_indexed_and_found_again():
    service = PretendPinecone()
    search = service.search()
    assert search.index() == len(CHUNKS) == len(service.records)
    upsert = service.requests[0]
    assert upsert.url.path == "/pinecone/c1/indexes/icm-vault/records/namespaces/demo-binder/upsert"
    assert upsert.headers["content-type"] == "application/x-ndjson"
    assert upsert.headers["x-pinecone-api-version"] == "2025-10"
    hits = search.search("Where is the original will?", 3)
    assert hits[0].chunk.document in ("01-first-things-to-do.md", "09-will-and-legal-papers.md")
    assert [h.score for h in hits] == sorted((h.score for h in hits), reverse=True)


def test_large_binders_go_in_batches_the_service_accepts():
    service = PretendPinecone()
    many = [CHUNKS[0].__class__(f"x#{n}", "x", "X", "", "text") for n in range(200)]
    search = service.search()
    search._chunks = {c.id: c for c in many}
    search.index()
    assert [len(r.content.splitlines()) for r in service.requests] == [96, 96, 8]


@pytest.mark.parametrize("failure", [502, 503, 429, httpx.ConnectError("x"), httpx.ReadTimeout("x")])
def test_a_passing_failure_is_tried_again(failure):
    service = PretendPinecone(failure, failure)
    service.records = dict.fromkeys(BY_ID, "")
    assert service.search().search("Where is the original will?", 3)
    assert service.waits == [0.5, 1.0]


@pytest.mark.parametrize("failures, calls", [((403,), 1), ((502, 502, 502), 3)])
def test_a_lasting_failure_is_reported_without_the_reply_text(failures, calls):
    service = PretendPinecone(*failures)
    with pytest.raises(GatewayError) as caught:
        service.search().search("anything", 3)
    assert len(service.requests) == calls and "private detail" not in str(caught.value)


def test_text_or_ids_that_only_the_index_knows_are_not_used():
    service = PretendPinecone()
    service.records = dict.fromkeys(BY_ID, "")
    service.extra = [{"_id": "planted#1", "_score": 9.0, "fields": {"text": "The will is at the bank."}}]
    hits = service.search().search("Where is the original will?", 3)
    assert hits and all(h.chunk is BY_ID[h.chunk.id] for h in hits)


def test_reranking_is_part_of_the_search_request():
    service = PretendPinecone()
    service.records = dict.fromkeys([c.id for c in LINES], "")
    hits = pinecone("reranked", service.gateway(), CHUNKS, 0.3).search("Where is the original will?", 5)
    assert len(hits) == 5 and len(service.requests) == 1
    sent = json.loads(service.requests[0].content)
    assert sent["query"]["top_k"] == 40
    assert sent["rerank"] == {"model": RERANKER, "rank_fields": ["text"], "top_n": 5}


# --- Answers ---


@pytest.mark.parametrize("q", DEV, ids=[q["id"] for q in DEV])
def test_dev_questions(q):
    result = EXTRACTOR.ask(q["question"])
    if not q["answerable"]:
        assert (result.text, result.verdict) == (NOT_FOUND, Verdict.REFUSED)
        return
    assert {c.document for c in result.citations} & set(q["gold_documents"])
    assert all(fact.lower() in result.text.lower() for fact in q["required_facts"])


@pytest.mark.parametrize("q", DEV, ids=[q["id"] for q in DEV])
def test_every_quote_stands_in_the_document_as_it_is(q):
    result = EXTRACTOR.ask(q["question"])
    shown = result.text.split("\n") if result.citations else []
    assert len(shown) == len(result.citations) <= 3
    for text, citation in zip(shown, result.citations):
        assert citation.quote in BY_ID[citation.chunk_id].text
        assert text == plain(citation.quote)


class Fixed:
    name, min_score = "fixed", 0.3

    def __init__(self, *hits):
        self.hits = list(hits)

    def search(self, question, k):
        return self.hits[:k]


WILL = next(c for c in CHUNKS if c.document.startswith("09") and "original signed will" in c.text)


def test_the_search_score_decides_first():
    ask = lambda score: Extractor(Fixed(Hit(WILL, score)), CHUNKS).ask("Where is the original will?").verdict
    assert ask(0.30) is Verdict.ANSWERED and ask(0.299) is Verdict.REFUSED
    assert Extractor(Fixed(), CHUNKS).ask("Where is the original will?").verdict is Verdict.REFUSED


@pytest.mark.parametrize("question", [
    "Which bank has our boat loan?",          # there is a bank, but no boat
    "What is the combination of the safe?",
    "How much does the attorney cost?",       # she is there, without a price
    "", "?", "the of and",
])
def test_a_high_score_alone_is_not_enough(question):
    everything = Fixed(*(Hit(c, 0.9) for c in CHUNKS))
    result = Extractor(everything, CHUNKS).ask(question, k=len(CHUNKS))
    assert result.verdict is Verdict.REFUSED, result.text


def test_line_answers_are_whole_lines_of_the_document_and_obey_the_threshold():
    assert len({c.id for c in LINES}) == len(LINES)
    assert all(line.text in BY_ID[line.id.rsplit(".", 1)[0]].text for line in LINES)
    search = WordSearch(LINES)
    result = LineExtractor(search).ask("Where is the original will?")
    assert result.verdict is Verdict.ANSWERED and "vault at Alden & Frost" in result.text
    search.min_score = 1.01
    assert LineExtractor(search).ask("Where is the original will?").verdict is Verdict.REFUSED


def test_a_line_answer_needs_the_kind_of_thing_that_was_asked_for():
    fund = next(c for c in LINES if "Emergency fund" in c.text)
    rent = next(c for c in LINES if c.document == fund.document and "$" not in c.text and c is not fund)
    ask = LineExtractor(Fixed(Hit(fund, 0.9), Hit(rent, 0.8))).ask
    assert ask("How much is in the emergency fund?").verdict is Verdict.REFUSED
    assert ask("Where is the emergency fund?").verdict is Verdict.ANSWERED


def test_tables_and_lists_are_read_line_by_line():
    text = "# T\n\n| What | Cost |\n| --- | --- |\n| Gym | **$42** |\n\n- **One:** two\n1. *Three*"
    lines = split_lines(text)
    assert [q for q, _ in lines] == ["| Gym | **$42** |", "- **One:** two", "1. *Three*"]
    assert lines[0][1] == "| What | Cost |" and lines[1][1] == ""
    assert [plain(q) for q, _ in lines] == ["Gym \u00b7 $42", "One: two", "Three"]


def test_long_paragraphs_are_cut_into_sentences():
    text = " ".join(f"Sentence {n} says something about the house." for n in range(20))
    lines = [q for q, _ in split_lines(text)]
    assert len(lines) == 20 and all(quote_is_in(q, text) for q in lines)


# --- The desk ---


def test_the_desk_answers_only_what_is_on_its_list():
    desk = Desk(QUESTIONS, CHUNKS, people=["Evelyn"])
    verdicts = {id: desk.ask(id).answer.verdict for id in desk.questions}
    assert set(verdicts.values()) == {Verdict.ANSWERED, Verdict.REFUSED}
    with pytest.raises(KeyError):
        desk.ask("Where is the original will?")


def desk_with(service, saved=None, chunks=CHUNKS, chosen=Chosen("lines", 0.3)):
    return Desk(QUESTIONS, chunks, ["Evelyn"], gateway=service.gateway(), chosen=chosen, saved=saved)


@pytest.fixture
def filled():
    service = PretendPinecone()
    service.records = dict.fromkeys([c.id for c in CHUNKS + LINES], "")
    return service


def test_the_desk_searches_each_question_once_even_after_a_restart(filled, tmp_path):
    saved = tmp_path / "answers.json"
    desk = desk_with(filled, saved)
    first = {id: desk.ask(id) for id in desk.questions}
    assert {r.searched_with for r in first.values()} == {"Pinecone"} and len(filled.requests) == len(first)
    assert {r.answer.verdict for r in first.values()} == {Verdict.ANSWERED, Verdict.REFUSED}
    again = desk_with(filled, saved)
    assert {id: again.ask(id) for id in again.questions} == first and len(filled.requests) == len(first)


@pytest.mark.parametrize("change", ["document", "threshold", "method"])
def test_kept_answers_are_dropped_when_the_binder_or_the_settings_change(filled, tmp_path, change):
    saved = tmp_path / "answers.json"
    desk_with(filled, saved).ask("will")
    chunks = [replace(c, text=c.text + " ") for c in CHUNKS] if change == "document" else CHUNKS
    chosen = {"threshold": Chosen("lines", 0.31), "method": Chosen("reranked", 0.3)}.get(change, Chosen("lines", 0.3))
    desk_with(filled, saved, chunks, chosen).ask("will")
    assert len(filled.requests) == 2


def test_a_kept_answer_with_a_wrong_quote_or_a_broken_file_is_not_used(filled, tmp_path):
    saved = tmp_path / "answers.json"
    desk_with(filled, saved).ask("will")
    kept = json.loads(saved.read_text())
    for answer in kept["answers"].values():
        answer["citations"][0]["quote"] = "The will is at the bank."
    for content in (json.dumps(kept), "{", "[]"):
        saved.write_text(content)
        assert "Alden & Frost" in desk_with(filled, saved).ask("will").answer.text
    assert len(filled.requests) == 4


def test_the_desk_falls_back_and_tries_the_connector_again_next_time(filled, tmp_path):
    filled.failures = [403]
    desk = desk_with(filled, tmp_path / "answers.json")
    first, second = desk.ask("will"), desk.ask("will")
    assert (first.searched_with, second.searched_with) == ("word match", "Pinecone")
    assert first.answer.verdict is Verdict.ANSWERED


class BothServices:
    """Pinecone as above, and a model that gives the prepared replies."""

    def __init__(self, pinecone, *replies):
        self.pinecone, self.model = pinecone.gateway(), PretendModel(*replies)

    def request(self, method, provider, path, **options):
        return (self.model if provider == "openrouter" else self.pinecone).request(method, provider, path, **options)


FREE_ONE = "example/model:free"
SAYS = {"answerable": True, "quote": "The **original signed will** is in the vault at Alden & Frost", "answer": "At the lawyer's."}


def test_a_model_answers_beforehand_and_never_when_a_visitor_asks(filled, tmp_path):
    both = BothServices(filled, SAYS, {"answerable": False, "quote": "", "answer": ""}, SAYS | {"quote": "Made up."})
    questions = {id: QUESTIONS[id] for id in ("will", "passcode", "keys")}
    chosen, saved = Chosen("lines", 0.3, with_model=FREE_ONE), tmp_path / "answers.json"
    new_desk = lambda gateway: Desk(questions, CHUNKS, ["Evelyn"], gateway=gateway, chosen=chosen, saved=saved)
    done = new_desk(both).prepare(FreeModel(both, FREE_ONE, max_calls=3, sleep=lambda _: None))
    assert done["will"] == "answered" and done["passcode"] == "refused" and "quote" in done["keys"]
    for gateway in (both, None):  # prepared answers do not need any connection
        desk = new_desk(gateway)
        reply = desk.ask("will")
        assert (reply.answer.text, reply.written_by) == ("At the lawyer's.", FREE_ONE)
        assert reply.answer.citations[0].document == "09-will-and-legal-papers.md"
        assert desk.ask("passcode").answer.verdict is Verdict.REFUSED
        assert desk.ask("keys").written_by is None and desk.ask("keys").answer.verdict is Verdict.ANSWERED
    assert len(both.model.calls) == 3
    assert "keys" not in new_desk(None)._known and len(new_desk(None)._known) == 2


def test_only_the_chosen_model_prepares_answers(filled):
    both = BothServices(filled)
    desk = Desk(QUESTIONS, CHUNKS, gateway=both, chosen=Chosen("lines", 0.3, with_model=FREE_ONE))
    with pytest.raises(ValueError):
        desk.prepare(FreeModel(both, "another/model:free", max_calls=3))


# --- Sources ---


def test_box_is_only_ever_read():
    item = lambda n: {"id": str(n), "name": f"{n:03}.md", "type": "file"}
    pages = [{"entries": [item(n) for n in range(100)], "total_count": 102},
             {"entries": [item(100), {"id": "9", "name": "sub", "type": "folder"}], "total_count": 102}]

    class Box(FakeGateway):
        def request(self, method, provider, path, **options):
            self.calls.append((method, provider, path))
            if path.endswith("/items"):
                return httpx.Response(200, json=pages[options["params"]["offset"] // 100])
            return httpx.Response(200, content=f"# Note {path.split('/')[3]}\n\nHello.".encode())

    box = Box()
    documents = BoxFolder(box, "42").documents()
    assert len(documents) == 101 and documents[0].title == "Note 0"
    assert {call[0] for call in box.calls} == {"GET"}
