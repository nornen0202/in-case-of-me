"""Opening an existing database. A refused file, and what lies beside it, stays byte for byte the same."""

import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import manage
from app.main import create_app
from app.settings import Settings
from core import ledger, store
from core.clock import SimulatedClock
from core.engine import Engine, Profile
from core.machine import Config, ContactConfirm, OwnerCheckIn, Phase
from core.outbox import Dispatcher, Inbox
from core.replay import Replay
from core.store import Store

ROOT = Path(__file__).parent.parent
NOW = datetime(2027, 1, 4, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def isolated_binder(tmp_path, monkeypatch):
    folder = tmp_path / "binder"
    folder.mkdir()
    monkeypatch.setattr("app.main.DEMO_BINDER", folder)


def snapshot(folder):
    return {p.name: p.read_bytes() for p in folder.iterdir() if p.is_file()}


def legacy(path):
    # Tables from before the format number existed.
    schema = store.SCHEMA.replace("    round INTEGER NOT NULL,\n", "").replace("'member', ", "")
    schema = schema[:schema.index("CREATE TABLE IF NOT EXISTS requests")] + schema[schema.index("CREATE TABLE IF NOT EXISTS outbox"):]
    with closing(sqlite3.connect(path)) as db:
        db.executescript(schema + ledger.SCHEMA + ledger.APPEND_ONLY_TRIGGERS)


def seed(path):
    db = Store(path, create=True)
    try:
        engine = Engine(db, SimulatedClock(NOW))
        for key in ("a", "b"):
            engine.enrol(Config(household_id=key), Profile("Test", "Other"))
    finally:
        db.close()


def test_legacy_never_runs_ddl_or_adds_tables(tmp_path):
    path = tmp_path / "old.sqlite"
    legacy(path)
    before = snapshot(tmp_path)
    try:
        with pytest.raises(store.IncompatibleDatabase):
            Store(path).close()
    finally:
        assert snapshot(tmp_path) == before


@pytest.mark.parametrize("command", ["web", "status", "tick", "links", "init"])
def test_legacy_rejected_by_every_entry_without_files_or_links(tmp_path, monkeypatch, capsys, command):
    settings = Settings(data_dir=tmp_path)
    legacy(settings.database)
    before = snapshot(tmp_path)
    monkeypatch.setattr(Settings, "from_env", classmethod(lambda cls: settings))
    monkeypatch.setattr(sys, "argv", ["manage", command] + (["never-read.json"] if command == "init" else []))
    try:
        if command == "web":
            with pytest.raises(store.IncompatibleDatabase):
                create_app(settings)
        else:
            assert manage.main() != 0
            assert not capsys.readouterr().out
    finally:
        assert snapshot(tmp_path) == before


@pytest.mark.parametrize("found", ["empty", "junk", "older", "newer", "unfinished"])
@pytest.mark.parametrize("left_behind", ["", "-wal", "-journal"])
def test_other_formats_are_refused_and_left_alone(tmp_path, found, left_behind):
    path = tmp_path / "found.sqlite"
    if found in {"empty", "junk"}:
        path.write_bytes(b"" if found == "empty" else b"not a database")
    else:
        seed(path)
        with closing(sqlite3.connect(path)) as db:
            db.execute(f"PRAGMA user_version = {store.FORMAT + {'older': -1, 'newer': 1}.get(found, 0)}")
    if found == "unfinished":
        (tmp_path / ".icm-initializing").mkdir()
    if left_behind:
        (tmp_path / (path.name + left_behind)).write_bytes(b"unresolved")
    before = snapshot(tmp_path)
    with pytest.raises(store.IncompatibleDatabase):
        Store(path).close()
    assert snapshot(tmp_path) == before


def test_an_old_demo_file_prevents_the_start_even_with_a_valid_real_one(tmp_path):
    settings = Settings(data_dir=tmp_path)
    seed(settings.database)
    legacy(settings.demo_database)
    before = snapshot(tmp_path)
    with pytest.raises(store.IncompatibleDatabase):
        create_app(settings)
    assert snapshot(tmp_path) == before


def test_no_fallback_or_overwrite_for_missing_file(tmp_path, monkeypatch):
    settings = Settings(data_dir=tmp_path / "absent")
    monkeypatch.setattr(Settings, "from_env", classmethod(lambda cls: settings))
    for cmd in ("tick", "status", "links"):
        monkeypatch.setattr(sys, "argv", ["manage", cmd])
        assert manage.main() != 0
    with pytest.raises(store.IncompatibleDatabase):
        create_app(settings)
    assert not settings.data_dir.exists()
    settings.data_dir.mkdir()
    settings.database.touch()
    with pytest.raises(store.IncompatibleDatabase):
        Store(settings.database, create=True)
    assert settings.database.read_bytes() == b""


def test_existing_healthy_release_can_be_revoked_then_reopened_safely(tmp_path):
    settings = Settings(data_dir=tmp_path)
    seed(settings.database)
    Store(settings.demo_database, disposable=True, create=True).close()
    clock = SimulatedClock(NOW)
    db = Store(settings.database)
    try:
        e = Engine(db, clock)
        def deliver():
            Dispatcher(e, {"inbox": Inbox(e)}).run_once("a")
        deliver()
        Replay(e, "a").tick_until(NOW + timedelta(days=24), deliver)
        e.handle("a", ContactConfirm(e.load("a")[1].episode))
        family = e.active_token("a", "family-1", "family")
        owner = e.active_token("a", "owner")
        assert family and owner
    finally:
        db.close()
    with TestClient(create_app(settings, clock=clock), follow_redirects=False) as c:
        assert c.get("/healthz").status_code == 200
        assert c.get("/f/" + family).status_code == 200
        assert c.post("/o/" + owner, data={"request_id": "a-new-form"}).status_code == 303
        assert c.get("/f/" + family).status_code == 404
        assert c.get("/demo").status_code == 200
    db = Store(settings.database)
    try:
        e = Engine(db, clock)
        assert e.load("a")[1].phase is Phase.ACTIVE
        assert e.find_token(family) is None
    finally:
        db.close()


def test_demo_sessions_survive_a_restart(tmp_path):
    from demo.sessions import DemoSessions

    path = tmp_path / "demo.sqlite"
    Store(path, disposable=True, create=True).close()
    demo = DemoSessions(path)
    sid = demo.create()
    demo.skip(sid, timedelta(days=21), "a-new-form")
    demo.store.close()
    demo = DemoSessions(path)
    assert demo.view(sid).state.phase is Phase.ALERTING
    demo.store.close()


@pytest.mark.parametrize("seconds", [-60, 7201])
def test_reopen_after_delivery_hold_on_owner_return(tmp_path, seconds):
    path = tmp_path / "return.sqlite"
    seed(path)
    st = Store(path)
    clock = SimulatedClock(NOW)
    try:
        e = Engine(st, clock)
        dispatcher = Dispatcher(e, {"inbox": Inbox(e)})

        def deliver():
            dispatcher.run_once("a")

        deliver()
        Replay(e, "a").tick_until(NOW + timedelta(days=24), deliver)
        e.handle("a", ContactConfirm(e.load("a")[1].episode))
        family = e.active_token("a", "family-1", "family")
        contact = e.active_token("a", "contact")
        assert family and contact
        clock = SimulatedClock(clock.now() + timedelta(seconds=seconds))
        e = Engine(st, clock)
        dispatcher = Dispatcher(e, {"inbox": Inbox(e)})
        e.handle("a", OwnerCheckIn())
        assert e.find_token(family) is None
        deliver()
        assert e.active_token("a", "contact") == contact
        with st.reading() as db:
            assert sum(x.kind == "DeliveryHold" for x in ledger.entries(db, "a")) == 1
    finally:
        st.close()
    st = Store(path)
    try:
        e = Engine(st, clock)
        s = e.load("a")[1]
        assert s.phase is Phase.ACTIVE and not s.missed and not s.episode and not s.notice_delivered
        assert e.find_token(family) is None and e.active_token("a", "contact") == contact
        Dispatcher(e, {"inbox": Inbox(e)}).run_once("a")
        assert e.load("a")[1].notice_delivered
    finally:
        st.close()


@pytest.mark.parametrize(("demo", "level", "journal"), [(False, 2, "delete"), (True, 1, "wal")])
def test_reopen_preserves_original_sync_level_and_journal(tmp_path, demo, level, journal):
    path = tmp_path / "isolated.sqlite"
    Store(path, disposable=demo, create=True).close()
    st = Store(path, disposable=demo)
    try:
        with st.reading() as db:
            assert db.execute("PRAGMA synchronous").fetchone() == (level,)
            assert db.execute("PRAGMA journal_mode").fetchone() == (journal,)
    finally:
        st.close()


DIES = """
import os, sys
from core.store import Store

demo, moment = sys.argv[2] == "demo", sys.argv[3]
db = Store(sys.argv[1], disposable=demo)
try:
    with db.transaction() as c:
        # With no room in memory the changed pages go to the file before the commit.
        c.execute("PRAGMA cache_size = 1")
        for n in range(500):
            c.execute("INSERT INTO requests VALUES ('a', ?)", (f"{n}-" + "x" * 200,))
        if moment == "before_commit":
            os._exit(9)
finally:
    os._exit(9)
"""


@pytest.mark.parametrize("demo, moment, left_behind", [
    (False, "before_commit", {"-journal"}), (True, "before_commit", {"-wal", "-shm"}),
    (True, "after_commit", {"-wal", "-shm"}),
])
def test_starts_again_after_a_killed_process_left_its_files(tmp_path, demo, moment, left_behind):
    path = tmp_path / "killed.sqlite"
    Store(path, disposable=demo, create=True).close()
    if not demo:
        path.unlink()
        seed(path)
    command = [sys.executable, "-c", DIES, str(path), "demo" if demo else "real", moment]
    assert subprocess.run(command, cwd=ROOT, timeout=180).returncode == 9
    assert {p.name.removeprefix(path.name) for p in tmp_path.glob(path.name + "-*")} == left_behind
    st = Store(path, disposable=demo)
    try:
        with st.reading() as db:
            assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
            saved = db.execute("SELECT count(*) FROM requests").fetchone()[0]
            assert saved == (500 if moment == "after_commit" else 0)
            if not demo:
                assert ledger.verify(db, "a").ok and ledger.verify(db, "b").ok
    finally:
        st.close()
