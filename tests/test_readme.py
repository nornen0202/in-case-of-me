"""What the README says: its links, its steps and its numbers."""

import json
import re
from collections import Counter
from pathlib import Path
from statistics import median

import pytest
from fastapi.testclient import TestClient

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
    return json.loads((ROOT / "eval" / "results" / f"{name}-20261228-seed20261226-n1000.json").read_text(encoding="utf-8"))


def row(start):
    line = next(line for line in README.splitlines() if line.startswith(f"| {start}"))
    return [int(n.replace(",", "")) for n in re.findall(r"\d[\d,]*", " ".join(line.replace("*", "").split("|")[2:]))]


def test_the_numbers_are_those_of_the_result_files():
    m1, without, with_ = result("m1"), result("m1b-without-anchor"), result("m1b-with-anchor")
    assert row("M1:") == [m1["unsafe_releases"], m1["duplicate_deliveries"]]
    assert f"opened in {m1['coverage']['released']} of the {m1['coverage']['schedules']:,} half-years" in README and m1["missed_releases"] == 0
    for start, run in ("M1b: 2,741 restores, without", without), ("M1b: the same", with_):
        assert row(start) == list(run["main"].values())
        assert run["coverage"]["restores"] == 2741 and run["coverage"]["schedules"] == 1000
    assert list(with_["known_limit"].values())[:2] == [1, 0] and "there was 1 more opening" in README
    seeds = [json.loads(p.read_text(encoding="utf-8")) for p in (ROOT / "eval/results/other-seeds").glob("m1b-with-anchor-20261228-*.json")]
    assert sorted(d["seed"] for d in seeds) == list(range(1, 12))
    assert not any(sum(d["main"].values()) + d["also"]["missed_releases"] + d["known_limit"]["released_beyond_reach"] for d in seeds)
    shown = [d["known_limit"]["shown_beyond_reach"] for d in seeds]
    longest = max(d["also"]["longest_open_against_the_rules_hours"] for d in seeds)
    visits = f"{sum(shown)} visits on {sum(n > 0 for n in shown)} of {len(seeds)} seeds"
    half_years = f"{sum(d['schedules_with']['one_beyond_reach'] for d in seeds)} of {sum(d['coverage']['schedules'] for d in seeds):,} half-years"
    how_long = f"{longest:,.0f} hours, about {longest / 24:.0f} days"
    design = (ROOT / "docs" / "DESIGN.md").read_text(encoding="utf-8")
    assert visits in README and half_years in README and how_long in README
    assert visits in design and how_long in design
    counts = (ROOT / "eval/results/m2-test-scored.txt").read_text(encoding="utf-8")
    counts = json.loads(re.search(r"counts: (\{.*\})", counts)[1].replace("'", '"'))
    assert row("20 with") == [counts["correct"], counts["wrong"], counts["wrongly_refused"]]
    assert row("6 without") == [counts["answered_unanswerable"], counts["rightly_refused"]]


def test_the_short_version_says_the_same_as_the_tables():
    said = next(line for line in README.splitlines() if line.startswith("**In short.**"))
    without, with_ = result("m1b-without-anchor"), result("m1b-with-anchor")
    assert f"with {with_['coverage']['restores']:,} restored disks, the binder opened once" in said
    assert list(with_["known_limit"].values())[:2] == [1, 0] and not any(with_["main"].values())
    assert f"shown on {list(without['main'].values())[1]:,} visits" in said
    right, wrong, _ = row("20 with")
    assert f"Of the 20 questions that the binder can answer, {right} were answered right and {wrong} wrong" in said
    assert row("6 without") == [0, 6] and "All 6 that it cannot answer were refused" in said


def test_each_result_is_said_to_belong_to_the_commit_that_it_names():
    named = lambda file: json.loads((ROOT / "eval" / "results" / file).read_text(encoding="utf-8"))
    simulated = {result(name)["commit"][:7] for name in ("m1", "m1b-without-anchor", "m1b-with-anchor")}
    assert len(simulated) == 1 and f"M1 and M1b to `{simulated.pop()}`" in README
    assert f"M2 to `{named('m2-test-raw.json')['commit'][:7]}`" in README
    assert f"M4b to `{named('m4b-20261228.json')['version_running']}`" in README


def test_the_repeated_runs_gave_the_same_numbers():
    for name in ("m1", "m1b-without-anchor", "m1b-with-anchor"):
        path = ROOT / "eval/results/repeat-20261229" / f"{name}-seed20261226-n1000.json"
        old, new = result(name), json.loads(path.read_text(encoding="utf-8"))
        assert old.keys() == new.keys() and new["commit"].startswith("190b57b")
        assert {key for key in old if old[key] != new[key]} <= {"commit", "date", "seconds"}


def test_the_wake_up_times_are_those_of_v3():
    steps = json.loads((ROOT / "ops/verification/V3.json").read_text(encoding="utf-8"))["steps"]
    samples = json.loads(next(s["output"] for s in steps if s["what"] == "every sample"))
    said = re.search(r"A visit wakes it: (.+?) \(\[V3\]", README)[1]
    assert Counter(s["method"] for s in samples) == {"GET": 10, "POST": 10}
    assert not any(s["failed"] for s in samples) and all(s["status_before"] == "suspended" for s in samples)
    assert "20 of 20 small requests" in said and '10 to `/healthz` and 10 presses of "Start over"' in said
    seconds = [s["seconds"] for s in samples]
    assert f"in {median(seconds):.1f} seconds at the median and {max(seconds):.1f} at most" in said


def test_the_numbers_about_the_running_cost_are_those_that_were_read():
    read = json.loads((ROOT / "eval/results/m4b-20261228.json").read_text(encoding="utf-8"))
    said = next(line for line in README.splitlines() if line.startswith("**What does it cost to run?**"))
    record, shown, value = read["from_the_agents_record"], read["3_shown_by_fly"], read["2_at_published_prices"]
    assert f"{read['hours']['between_the_readings']:.1f} hours" in said and "In one minute of that day there was activity" in said
    assert len(read["by_time"]["activity_that_is_not_a_scheduled_wake_up"]) == 1
    assert f"woke up {record['scheduled_wake_ups']} times" in said
    assert f"asked the model {record['recheck_of_december_28']['model_calls']} questions" in said
    assert f"used {read['1_usage_in_the_stretch']['cpu_time_sec']['difference']:.0f} seconds of CPU time" in said
    assert "from {} to {} cents".format(*shown["cents"]) in said
    assert not value["used_as_a_result"] and value["check"]["month_at_published_prices"] < value["check"]["month_shown"] / 2
    assert "less than half" in said and "$" not in said  # so no cost per month either


def test_what_right_means_and_which_answers_leave_something_out_is_said():
    scored = (ROOT / "eval/results/m2-test-scored.txt").read_text(encoding="utf-8")
    missing = re.search(r"'answer_text_missing_fact': (\d+)", scored)[1]
    raw = json.loads((ROOT / "eval/results/m2-test-raw.json").read_text(encoding="utf-8"))["questions"]
    answered = [q for q in raw if not q["refused"]]
    assert f"In {missing} of the {len(answered)} answers" in README and f"answer_text_missing_fact: {missing}" in README
    broken = next(q["answered"] for q in raw if q["id"] == "q24")
    assert broken.endswith("(") and f'"{broken}"' in README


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
    held = lambda: phase() == "ACTIVE" and "Reason: anchor mismatch" in page() and client.get("/demo/binder").status_code == 403
    assert held()
    # "Steps 7 and 8 also work on their own": the same two for someone who has pressed nothing yet.
    client = TestClient(client.app, follow_redirects=False)
    assert not client.cookies and named[6][1] in page()
    assert client.post("/demo/show").status_code == 303
    assert "They do not fit" in page() and phase() == "AWAITING_CONFIRMATION"
    ruth()
    assert held()
