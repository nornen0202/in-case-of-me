"""What the README says: its links, its steps and its numbers."""

import json
import re
from pathlib import Path

import pytest

from tests.test_app import Home, press

ROOT = Path(__file__).parent.parent
README = (ROOT / "README.md").read_text(encoding="utf-8")
# [words](address "title"). A link to a test names the test in its title.
TITLED = re.findall(r'\]\(([^)\s]+)(?: "([^"]*)")?\)', README)
LINKS = [link for link, _ in TITLED if not link.startswith("http")]


def anchors(path):
    """The names that GitHub gives to the headings of a document."""
    headings = re.findall(r"^#+ (.+)$", path.read_text(encoding="utf-8"), re.M)
    return {re.sub(r"[^\w\- ]", "", h.lower()).replace(" ", "-") for h in headings}


@pytest.mark.parametrize("link", sorted(set(LINKS)))
def test_every_link_leads_somewhere(link):
    path, _, heading = link.partition("#")
    assert (ROOT / path).exists()
    assert not heading or heading in anchors(ROOT / path)


def test_every_test_that_the_readme_relies_on_is_there():
    named = [(link, title) for link, title in TITLED if link.startswith("tests/")]
    assert len(named) == README.count("](tests/") >= 3
    for link, title in named:
        code = (ROOT / link).read_text(encoding="utf-8")
        assert title and re.search(rf"^def {re.escape(title)}\(", code, re.M), (link, title)


def test_the_pictures_are_small():
    pictures = [link for link in LINKS if link.endswith(".png")]
    assert pictures and all((ROOT / p).stat().st_size <= 300_000 for p in pictures)


def result(name):
    return json.loads((ROOT / "eval" / "results" / f"{name}-20261226-seed20261226-n1000.json").read_text(encoding="utf-8"))


def row(start):
    line = next(line for line in README.splitlines() if line.startswith(f"| {start}"))
    return [int(n.replace(",", "")) for n in re.findall(r"\d[\d,]*", " ".join(line.replace("*", "").split("|")[2:]))]


def test_the_numbers_are_those_of_the_result_files():
    m1, without, with_ = result("m1"), result("m1b-without-anchor"), result("m1b-with-anchor")
    assert row("M1:") == [m1["unsafe_releases"], m1["duplicate_deliveries"]]
    assert f"it opened {m1['coverage']['released']} times" in README and m1["missed_releases"] == 0
    for start, run in ("M1b: 2,741 restores, without", without), ("M1b: the same", with_):
        assert row(start) == list(run["main"].values())
        assert run["coverage"]["restores"] == 2741 and run["coverage"]["schedules"] == 1000
    assert list(with_["known_limit"].values())[:2] == [1, 0] and "there was 1 more opening" in README
    counts = (ROOT / "eval/results/m2-test-scored.txt").read_text(encoding="utf-8")
    counts = json.loads(re.search(r"counts: (\{.*\})", counts)[1].replace("'", '"'))
    assert row("20 with") == [counts["correct"], counts["wrong"], counts["wrongly_refused"]]
    assert row("6 without") == [counts["answered_unanswerable"], counts["rightly_refused"]]


def test_the_steps_of_the_first_minute_work_as_written(tmp_path):
    steps = re.findall(r"^\d\. (.+)$", README.split("## Try it in 60 seconds")[1].split("\n## ")[0], re.M)
    named = [re.findall(r"\*\*(.+?)\*\*", step) for step in steps]
    assert named == [
        ["Skip 3 weeks"], ["Skip 3 days"], ["Evelyn cannot answer"], ["Open the binder"],
        ["A pipe burst. How do I turn off the water to the whole house?"], ["See it in the paper"],
        ["Try it", "Show me that moment"], ["Evelyn cannot answer"],
    ]
    client = Home(tmp_path).client
    page = lambda path="/demo": client.get(path).text
    phase = lambda: re.search(r'data-phase="(\w+)"', page())[1]
    ruth = lambda: press(client, "/demo/act", action="confirm", episode=re.search(r'name="episode" value="([^"]+)"', page())[1])
    assert named[0][0] in page()
    press(client, "/demo/skip", days=21)
    assert phase() == "ALERTING" and named[1][0] in page()
    press(client, "/demo/skip", days=3)
    assert phase() == "AWAITING_CONFIRMATION" and named[2][0] in page()
    ruth()
    assert phase() == "RELEASED" and named[3][0] in page()
    assert named[4][0] in page("/demo/binder")
    answer = page("/demo/binder?question=water")
    paper = re.search(r'href="([^"#]+)[^"]*">See it in the paper', answer)[1].replace("&amp;", "&")
    assert "<mark" in page(paper)
    assert named[6][0] in page(paper) and named[6][1] in page()
    client.post("/demo/show")
    assert "They do not fit" in page() and phase() == "AWAITING_CONFIRMATION"
    ruth()
    assert phase() == "ACTIVE" and "Reason: anchor mismatch" in page() and client.get("/demo/binder").status_code == 403
