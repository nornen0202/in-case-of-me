"""The parts of the pages that need no server: papers with marked quotes, tabs, time asleep."""

import re
from html import unescape
from pathlib import Path

import pytest

from app.paper import draw, find
from app.shelves import TABS, shelve
from app.sleep import SleepWatch, in_words
from binder.documents import Document
from binder.sources import LocalFolder

PAPERS = LocalFolder(Path(__file__).parent.parent / "demo" / "binder").documents()


# --- Papers ---


@pytest.mark.parametrize("paper", PAPERS, ids=lambda p: p.name)
def test_a_drawn_paper_has_every_word_of_the_file(paper):
    words = lambda text: re.findall(r"[\w$%.,:;'\"()/@&+-]*\w[\w$%.,:;'\"()/@&+-]*", text)
    in_file = re.sub(r"^(#+|[-*]|\d+\.) |\*", "", paper.text.replace("|", " "), flags=re.M)
    on_page = unescape(re.sub(r"<[^>]+>", "", re.sub(r"</(th|td|li|p|h\d)>|<br>", " ", draw(paper.text))))
    assert words(on_page) == words(in_file) and len(words(in_file)) > 40


def test_anything_that_looks_like_html_stays_text():
    drawn = draw('# <script>x</script>\n\n<img src=x onerror="y">\n\n- <b>a</b> & b\n\n| <i>c</i> | d |\n| --- | --- |\n| 1 | "2" |')
    assert set(re.findall(r"</?(\w+)", drawn)) == {"h2", "p", "ul", "li", "div", "table", "thead", "tbody", "tr", "th", "td"}
    assert "&lt;script&gt;x&lt;/script&gt;" in drawn and "onerror=&#34;y&#34;" in drawn


def test_a_quote_is_marked_across_items_and_inside_bold_text():
    text = "- **One thing:** first.\n- Second.\n\nEnd."
    assert draw(text, ["thing:** first.\n- Sec"]) == (
        '<ul><li><strong>One </strong><mark id="quote"><strong>thing:</strong> first.</mark></li>'
        "<li><mark>Sec</mark>ond.</li></ul>\n<p>End.</p>")


def test_a_quote_may_differ_in_case_and_spacing_and_a_missing_one_marks_nothing():
    text = "He said:\nTurn  the LEVER."
    assert text[slice(*find("turn the lever", text))] == "Turn  the LEVER"
    assert find("turn the wheel", text) is None and find(" ", text) is None
    assert "<mark" not in draw(text, ["turn the wheel"])


# --- Tabs ---


def test_every_paper_is_under_exactly_one_tab():
    tabs = shelve(PAPERS)
    assert [tab for tab, _ in tabs] == list(TABS)
    assert sorted(d.name for _, found in tabs for d in found) == sorted(d.name for d in PAPERS)


def test_a_paper_that_no_tab_knows_is_not_lost():
    new = Document("99-new.md", "New", "Text")
    assert shelve([*PAPERS, new])[-1] == ("Other papers", [new])


# --- Time asleep ---


class Clocks:
    awake = total = 100.0

    def __call__(self):
        return [self.awake, self.total]

    def pass_awake(self, seconds):
        self.awake += seconds
        self.total += seconds

    def sleep(self, seconds):
        self.total += seconds


def test_the_visit_that_wakes_the_sprite_is_told_how_long_it_slept():
    clocks = Clocks()
    watch = SleepWatch(clocks)
    assert watch.look().just_woke_after is None
    clocks.pass_awake(30), clocks.sleep(1380), clocks.pass_awake(1)
    nap = watch.look()
    assert nap.just_woke_after == 1380 and (nap.asleep, nap.total) == (1380, 1511)
    clocks.pass_awake(5)
    assert watch.look().just_woke_after == 1380  # the style sheet and the next page
    clocks.pass_awake(40)
    assert watch.look().just_woke_after is None


def test_a_sprite_woken_by_something_else_does_not_credit_the_visit():
    clocks = Clocks()
    watch = SleepWatch(clocks)
    clocks.pass_awake(30), clocks.sleep(600), clocks.pass_awake(120)
    assert watch.look().just_woke_after is None
    # A tick ran in between: only the time after it counts.
    clocks.pass_awake(20), clocks.sleep(900), clocks.pass_awake(2)
    tick = clocks()
    clocks.pass_awake(25), clocks.sleep(300), clocks.pass_awake(1)
    assert watch.look(tick).just_woke_after == 300


def test_clocks_from_before_a_restart_are_ignored_and_no_clocks_means_no_claim():
    clocks = Clocks()
    watch = SleepWatch(clocks)
    assert watch.look([5000.0, 90000.0]).just_woke_after is None
    clocks.awake = clocks.total = 3.0
    nap = watch.look()
    assert nap.just_woke_after is None and nap.asleep == 0
    assert SleepWatch(lambda: None).look() is None


def test_time_in_words():
    assert [in_words(s) for s in (12, 60, 1380, 5400, 7200, 200000)] == [
        "12 seconds", "1 minute", "23 minutes", "90 minutes", "2 hours", "2 days"]
