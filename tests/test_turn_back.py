"""Checkpoints on the try-it page: a restored disk must not open the binder or show it."""

import re
from contextlib import closing
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.settings import Settings
from core import anchor, ledger
from core.clock import SimulatedClock, SystemClock
from core.machine import ContactConfirm, ContactDeny, OwnerCheckIn, Phase
from core.store import Store
from demo.outside import DISK
from demo.sessions import KEEP_FOR, MAX_SKIP, DemoSessions
from demo.story import HOUR, tell


class Visit:
    """One visitor's session, pressing buttons that each carry a fresh id."""

    def __init__(self, demo, session=None):
        self.demo, self.id, self.n = demo, session or demo.create(), 0

    def _press(self):
        self.n += 1
        return f"press-{self.n}-{self.id[:6]}"

    def skip(self, **time):
        left = timedelta(**time)
        while left:  # the longest button is three weeks
            step = min(left, MAX_SKIP)
            self.demo.skip(self.id, step, self._press())
            left -= step
        return self

    def send(self, event):
        self.demo.send(self.id, event, self._press())
        return self

    def save(self):
        self.demo.save_checkpoint(self.id, self._press())
        return self

    def restore(self):
        self.demo.restore(self.id, self._press())
        return self

    @property
    def view(self):
        return self.demo.view(self.id)

    @property
    def phase(self):
        return self.view.state.phase

    def confirm(self):
        return self.send(ContactConfirm(self.view.state.episode))

    def asked(self):
        self.skip(days=24)
        assert self.phase is Phase.AWAITING_CONFIRMATION
        return self

    def opened(self):
        self.asked().confirm()
        assert self.phase is Phase.RELEASED
        return self

    def rows(self):
        with self.demo.store.reading() as db:
            return ledger.entries(db, self.id)


@pytest.fixture
def demo(tmp_path):
    path = tmp_path / "demo.sqlite"
    Store(path, disposable=True, create=True).close()
    demo = DemoSessions(path, SimulatedClock(SystemClock().now()))
    yield demo
    demo.store.close()


@pytest.fixture
def visit(demo):
    return Visit(demo)


@pytest.mark.parametrize("hours", [0, 1])
def test_an_erased_answer_does_not_let_the_contact_open_the_binder(visit, hours):
    visit.asked().save()
    if hours:
        visit.skip(hours=hours)
    visit.send(OwnerCheckIn())
    assert visit.phase is Phase.ACTIVE
    visit.restore()
    assert visit.phase is Phase.AWAITING_CONFIRMATION and not visit.view.fits  # the disk says: still asking
    assert "OwnerCheckIn" not in {row.kind for row in visit.rows()}
    visit.confirm()
    view = visit.view
    assert view.state.phase is Phase.ACTIVE and view.state.missed == 0 and view.fits
    held = next(row for row in visit.rows() if row.kind == anchor.HELD)
    assert held.data["actions"][0]["reason"] == "anchor mismatch" and held.data["epoch"] == 2
    assert not visit.demo.may_read(visit.id)
    assert view.checkpoint.prevented == "opened"
    assert "Ruth\u2019s answer would have opened the binder" in tell(view).happened


def test_without_the_copy_outside_the_same_presses_would_open_it(demo, monkeypatch):
    """So the sentences on the page are true, and the tests here test something."""
    monkeypatch.setattr(demo, "_outside", None)
    monkeypatch.setattr(demo, "_fits", lambda session_id: True)
    session = demo.create()
    state = lambda: demo._open(session)[0].load(session)[1]
    demo.skip(session, timedelta(days=21), "press-0")
    demo.skip(session, timedelta(days=3), "press-1")
    demo.save_checkpoint(session, "press-2")
    demo.skip(session, timedelta(hours=1), "press-3")
    demo.send(session, OwnerCheckIn(), "press-4")
    assert state().phase is Phase.ACTIVE
    demo.restore(session, "press-5")
    demo.send(session, ContactConfirm(state().episode), "press-6")
    assert state().phase is Phase.RELEASED and demo.may_read(session)
    demo.save_checkpoint(session, "press-7")
    demo.send(session, OwnerCheckIn(), "press-8")
    assert not demo.may_read(session)
    demo.restore(session, "press-9")
    assert demo.may_read(session)


def test_after_a_restore_nothing_opens_without_three_new_weeks_and_a_new_confirmation(visit):
    visit.asked().save().send(OwnerCheckIn()).restore().confirm()
    episodes = {visit.view.state.episode}
    visit.confirm().skip(days=20)
    assert visit.phase is Phase.ACTIVE
    visit.skip(days=4)
    assert visit.phase is Phase.AWAITING_CONFIRMATION and visit.view.state.episode not in episodes
    assert not visit.demo.may_read(visit.id)
    visit.confirm()
    assert visit.phase is Phase.RELEASED and visit.demo.may_read(visit.id)


def test_a_binder_that_a_restore_opened_again_is_not_shown(visit):
    visit.opened().save()
    assert visit.demo.may_read(visit.id)
    visit.skip(hours=1).send(OwnerCheckIn())
    assert not visit.demo.may_read(visit.id)
    visit.restore()
    assert visit.phase is Phase.RELEASED  # the disk says: open
    assert not visit.demo.may_read(visit.id)
    view = visit.view
    assert view.state.phase is Phase.ACTIVE and view.checkpoint.prevented == "shown" and view.fits
    assert "Daniel would be reading it now" in tell(view).happened


def test_the_next_tick_notices_too(visit):
    visit.asked().save().send(ContactDeny(visit.view.state.episode)).restore()
    assert tell(visit.view).skip is None and not visit.view.fits
    visit.skip(hours=1)
    assert visit.phase is Phase.ACTIVE and visit.view.fits
    assert [row.kind for row in visit.rows()].count(anchor.HELD) == 1


def test_an_owner_who_answers_on_the_restored_disk_is_believed_at_once(visit):
    visit.asked().save().send(OwnerCheckIn()).skip(hours=1).restore().send(OwnerCheckIn())
    assert visit.phase is Phase.ACTIVE and visit.view.state.answered_this_cycle
    assert tell(visit.view).skip == HOUR  # the two ends still differ until the next tick
    visit.skip(hours=1)
    assert visit.view.fits and visit.phase is Phase.ACTIVE


def test_a_restore_with_nothing_in_between_changes_nothing(visit):
    visit.opened().save()
    before = visit.view
    visit.restore()
    after = visit.view
    assert (after.state, after.disk, after.outside, after.fits) == (before.state, before.disk, before.outside, True)
    assert after.inboxes == before.inboxes and visit.demo.may_read(visit.id)


def test_the_clock_goes_on_and_the_copy_outside_stays(visit):
    visit.asked().save().skip(hours=5).send(OwnerCheckIn())
    before = visit.view
    visit.restore()
    after = visit.view
    assert after.now == before.now and after.outside == before.outside and after.disk.seq < before.disk.seq
    assert after.checkpoint.saved_at == before.now - timedelta(hours=5)
    assert after.checkpoint.phase is Phase.AWAITING_CONFIRMATION


def test_there_is_one_checkpoint_and_a_new_one_replaces_it(visit):
    visit.restore()  # nothing to restore yet: nothing happens
    assert visit.view.checkpoint is None and visit.phase is Phase.ACTIVE
    visit.save().asked().save().send(OwnerCheckIn()).restore()
    assert visit.phase is Phase.AWAITING_CONFIRMATION


def test_the_same_restore_form_counts_once(visit):
    visit.asked().save()
    visit.demo.restore(visit.id, "one-form")
    visit.send(OwnerCheckIn())
    visit.demo.restore(visit.id, "one-form")
    assert visit.phase is Phase.ACTIVE


def everything_about(demo, session):
    with demo.store.reading() as db:
        names = {t: key for t, key in DISK.items()} | {t: "id" for t in ("demo_sessions", "demo_outside", "demo_checkpoints")}
        return {t: db.execute(f"SELECT * FROM {t} WHERE {key} = ? ORDER BY rowid", (session,)).fetchall() for t, key in names.items()}


def test_sessions_do_not_touch_each_other(demo):
    one, other = Visit(demo), Visit(demo)
    one.asked().save()
    other.opened().save()
    untouched = everything_about(demo, other.id)
    one.send(OwnerCheckIn()).restore().confirm()
    assert not demo.may_read(one.id)
    assert everything_about(demo, other.id) == untouched
    assert other.id not in str(everything_about(demo, one.id))


def test_the_checkpoint_is_deleted_with_its_session(demo):
    old = Visit(demo).asked().save()
    assert all(everything_about(demo, old.id).values())
    demo._real.advance(KEEP_FOR)
    demo.forget_old_sessions()
    assert not any(everything_about(demo, old.id).values())
    with demo.store.reading() as db:
        tables = [t for (t,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")]
        assert not [t for t in tables if old.id in str(db.execute(f"SELECT * FROM {t}").fetchall())]


def test_a_session_from_the_version_before_goes_on(demo, tmp_path):
    """The file on the Sprite was made without the two tables, and its sessions without an anchor."""
    visit = Visit(demo)
    with demo.store.transaction() as db:
        db.execute("DROP TABLE demo_outside")
        db.execute("DROP TABLE demo_checkpoints")
        db.execute("DELETE FROM ledger WHERE household_id = ? AND kind = ?", (visit.id, anchor.STARTED))
    with closing(DemoSessions(tmp_path / "demo.sqlite", demo._real).store) as store:
        assert store
    assert visit.view.outside is None and visit.view.fits
    visit.opened()
    assert visit.view.outside.phase == "RELEASED" and demo.may_read(visit.id)


# --- The page ---


@pytest.fixture
def client(tmp_path):
    settings = Settings(data_dir=tmp_path)
    Store(settings.demo_database, disposable=True, create=True).close()
    Store(settings.database, create=True).close()
    with TestClient(create_app(settings), follow_redirects=False) as client:
        yield client


def press(client, path, **data):
    if data.get("days", 0) > MAX_SKIP.days:
        press(client, path, days=MAX_SKIP.days)
        data["days"] -= MAX_SKIP.days
    page = client.get("/demo").text
    find = lambda name: re.search(rf'name="{name}" value="([^"]*)"', page).group(1)
    reply = client.post(path, data={"request_id": find("request_id"), "episode": find("episode")} | data)
    assert reply.status_code == 303
    return client.get("/demo").text


def phase_and_fit(page):
    return re.search(r'data-phase="(\w+)"', page).group(1), re.search(r'id="fits">(.*?)<', page).group(1)


def test_one_press_leads_to_the_moment_after_a_restore(client):
    page = press(client, "/demo/show")
    assert phase_and_fit(page) == ("AWAITING_CONFIRMATION", "They do not fit")
    assert "Evelyn never said otherwise" in page
    page = press(client, "/demo/act", action="confirm")
    assert phase_and_fit(page) == ("ACTIVE", "They fit")
    assert "Reason: anchor mismatch" in page and "would have opened the binder" in page
    assert client.get("/demo/binder").status_code == 403


def test_the_hints_lead_through_the_scene_in_which_the_binder_was_open(client):
    hint = lambda page: re.search(r'<p id="next">(.*?)</p>', page).group(1)
    page = press(client, "/demo/skip", days=24)
    assert "save a checkpoint" in hint(page) and "Skip 1 hour" not in page
    page = press(client, "/demo/act", action="confirm")
    page = press(client, "/demo/checkpoint", action="save")
    assert "press Evelyn" in hint(page) and "Skip 1 hour" in page
    press(client, "/demo/skip", hours=1)
    page = press(client, "/demo/act", action="check_in")
    assert "restore the checkpoint" in hint(page)
    page = press(client, "/demo/checkpoint", action="restore")
    assert phase_and_fit(page) == ("RELEASED", "They do not fit") and "Open the binder as Daniel" in hint(page)
    for way in ("?document=01-first-things-to-do.md", "?question=water", ""):
        refused = client.get("/demo/binder" + way)
        assert refused.status_code == 403 and "Call Ruth" not in refused.text and "shut-off" not in refused.text
    assert phase_and_fit(client.get("/demo").text) == ("ACTIVE", "They fit")


def test_the_page_says_what_its_copy_outside_is(client):
    page = client.get("/demo").text
    assert "a second table that a restore does not touch. The real household keeps it in Pinecone." in page


@pytest.mark.parametrize("data", [{}, {"days": 0}, {"hours": 24}, {"days": 21, "hours": 1}, {"days": -1, "hours": 1}])
def test_a_skip_has_limits(client, data):
    assert client.post("/demo/skip", data=data | {"request_id": "12345678"}).status_code == 422


def test_checkpoints_need_a_known_action(client):
    form = {"action": "save", "request_id": "12345678"}
    assert client.post("/demo/checkpoint", data=form).status_code == 303
    assert client.post("/demo/checkpoint", data=form | {"action": "delete"}).status_code == 422
