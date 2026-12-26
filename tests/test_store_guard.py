"""합성 DB로만 시험한다. 실패한 열기는 파일과 부속 파일을 그대로 둬야 한다."""

import json
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timedelta, timezone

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

NOW = datetime(2027, 1, 4, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def isolated_binder(tmp_path, monkeypatch):
    folder = tmp_path / "binder"
    folder.mkdir()
    monkeypatch.setattr("app.main.DEMO_BINDER", folder)


def snapshot(folder):
    return {p.name: p.read_bytes() for p in folder.iterdir() if p.is_file()}


def legacy(path):
    # 이전 롤의 outbox와 토큰 제약. 데이터가 없어도 호환되지 않는다.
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


@pytest.mark.parametrize("corruption", [
    "empty", "junk", "missing_round", "token_constraint", "trigger", "version",
    "invalid_json", "last_tick", "unknown_phase", "naive", "boolean", "negative",
    "bad_grace", "config", "profile", "link", "ledger", "journal", "wal", "orphan", "null_token", "empty_token",
])
def test_partial_or_unreadable_is_never_repaired(tmp_path, corruption):
    path = tmp_path / "broken.sqlite"
    if corruption in {"empty", "junk"}:
        path.write_bytes(b"" if corruption == "empty" else b"not a database")
    else:
        seed(path)
        sql = {
            "missing_round": "ALTER TABLE outbox DROP COLUMN round",
            "token_constraint": "ALTER TABLE tokens RENAME TO obsolete; CREATE TABLE tokens AS SELECT * FROM obsolete",
            "trigger": "DROP TRIGGER ledger_no_delete",
            "version": "PRAGMA user_version = 45",
            "invalid_json": "UPDATE households SET state='{' WHERE id='b'",
            "profile": "UPDATE households SET profile='{}' WHERE id='b'",
            "config": "UPDATE households SET config='{}' WHERE id='b'",
            "link": "UPDATE tokens SET role='family' WHERE role='member' AND household_id='b'",
            "ledger": "DROP TRIGGER ledger_no_update; UPDATE ledger SET data='{}';" + ledger.APPEND_ONLY_TRIGGERS,
            "orphan": "DELETE FROM households WHERE id='b'",
            "null_token": "UPDATE tokens SET token=NULL WHERE role='owner' AND household_id='b'",
            "empty_token": "UPDATE tokens SET token='' WHERE role='owner' AND household_id='b'",
        }
        with closing(sqlite3.connect(path, isolation_level=None)) as db:
            if corruption in sql:
                db.executescript(sql[corruption])
            elif corruption in {"wal", "journal"}:
                pass
            else:
                state = json.loads(db.execute("SELECT state FROM households WHERE id='b'").fetchone()[0])
                if corruption == "last_tick":
                    del state["last_tick_at"]
                else:
                    state.update({
                        "unknown_phase": {"phase": "UNSURE"}, "naive": {"last_seen_at": "2027-01-01"},
                        "boolean": {"notice_delivered": 1}, "negative": {"missed": -1},
                        "bad_grace": {"phase": "AWAITING_CONFIRMATION", "missed": 3},
                    }[corruption])
                db.execute("UPDATE households SET state=? WHERE id='b'", (json.dumps(state),))
        if corruption in {"wal", "journal"}:
            (tmp_path / ("broken.sqlite-" + corruption)).write_bytes(b"unresolved")
    before = snapshot(tmp_path)
    with pytest.raises(store.IncompatibleDatabase):
        Store(path).close()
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


def test_existing_incomplete_demo_prevents_start_even_with_a_valid_real_db(tmp_path):
    settings = Settings(data_dir=tmp_path)
    seed(settings.database)
    Store(settings.demo_database, disposable=True, create=True).close()
    with closing(sqlite3.connect(settings.demo_database)) as db:
        db.execute("DROP TABLE demo_messages")
    before = snapshot(tmp_path)
    with pytest.raises(store.IncompatibleDatabase):
        create_app(settings)
    assert snapshot(tmp_path) == before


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
        assert c.post("/o/" + owner).status_code == 303
        assert c.get("/f/" + family).status_code == 404
        assert c.get("/demo").status_code == 200
    db = Store(settings.database)
    try:
        e = Engine(db, clock)
        assert e.load("a")[1].phase is Phase.ACTIVE
        assert e.find_token(family) is None
    finally:
        db.close()


@pytest.mark.parametrize("disposable", [False, True])
def test_invalid_file_never_opens_for_writing_even_in_demo_mode(tmp_path, monkeypatch, disposable):
    path = tmp_path / "wrong.sqlite"
    legacy(path)
    origins, sql = [], []
    connect = sqlite3.connect

    def trace(location, *args, **kwargs):
        origins.append((location, kwargs.get("uri")))
        c = connect(location, *args, **kwargs)
        c.set_trace_callback(sql.append)
        return c

    monkeypatch.setattr(sqlite3, "connect", trace)
    with pytest.raises(store.IncompatibleDatabase):
        Store(path, disposable=disposable)
    assert origins == [(path.as_uri() + "?mode=ro&immutable=1", True)]
    assert not any(q.startswith(("CREATE", "ALTER", "INSERT", "UPDATE", "DELETE"))
                   or "journal_mode" in q.lower() for q in sql)


def test_demo_reopen_requires_the_session_and_its_household(tmp_path):
    from demo.sessions import DemoSessions

    path = tmp_path / "demo.sqlite"
    Store(path, disposable=True, create=True).close()
    demo = DemoSessions(path)
    sid = demo.create()
    demo.skip(sid, timedelta(days=21))
    demo.store.close()
    demo = DemoSessions(path)
    assert demo.view(sid).state.phase is Phase.ALERTING
    demo.store.close()
    with closing(sqlite3.connect(path)) as db:
        db.execute("DELETE FROM demo_sessions")
        db.commit()
    before = snapshot(tmp_path)
    with pytest.raises(store.IncompatibleDatabase):
        DemoSessions(path)
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("command", ["status", "tick", "links"])
def test_cli_refuses_partial_state_with_no_side_effects(tmp_path, monkeypatch, capsys, command):
    settings = Settings(data_dir=tmp_path)
    seed(settings.database)
    with closing(sqlite3.connect(settings.database)) as db:
        db.execute("UPDATE households SET state='{}' WHERE id='b'")
        db.commit()
    before = snapshot(tmp_path)
    monkeypatch.setattr(Settings, "from_env", classmethod(lambda cls: settings))
    monkeypatch.setattr(sys, "argv", ["manage", command])
    assert manage.main() == 2
    assert not capsys.readouterr().out
    assert snapshot(tmp_path) == before


def test_reject_same_name_but_incomplete_token_check(tmp_path):
    path = tmp_path / "old-check.sqlite"
    with closing(sqlite3.connect(path)) as db:
        db.executescript(store.SCHEMA.replace("'member', ", "") + ledger.SCHEMA + ledger.APPEND_ONLY_TRIGGERS)
    before = snapshot(tmp_path)
    with pytest.raises(store.IncompatibleDatabase):
        Store(path)
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("damage", ["missing_notice", "false_receipt", "invalid_round", "moved_clock"])
def test_active_needs_consistent_current_delivery_and_dates(tmp_path, damage):
    path = tmp_path / "main.sqlite"
    seed(path)
    with closing(sqlite3.connect(path)) as db:
        if damage == "missing_notice":
            db.execute("DELETE FROM outbox WHERE household_id='a'")
        elif damage == "invalid_round":
            db.execute("UPDATE outbox SET round='x' WHERE household_id='a'")
        else:
            state = json.loads(db.execute("SELECT state FROM households WHERE id='a'").fetchone()[0])
            if damage == "false_receipt":
                state["notice_delivered"] = True
            else:
                state["cycle_ends_at"] = state["grid_start"]
            db.execute("UPDATE households SET state=? WHERE id='a'", (json.dumps(state),))
        db.commit()
    before = snapshot(tmp_path)
    with pytest.raises(store.IncompatibleDatabase):
        Store(path).close()
    assert snapshot(tmp_path) == before


def test_cannot_invent_first_alert_delivery(tmp_path):
    path = tmp_path / "main.sqlite"
    seed(path)
    st = Store(path)
    clock = SimulatedClock(NOW)
    e = Engine(st, clock)
    dispatcher = Dispatcher(e, {"inbox": Inbox(e)})

    def deliver():
        dispatcher.run_once("a")

    deliver()
    Replay(e, "a").tick_until(NOW + timedelta(days=21), deliver)
    assert e.load("a")[1].phase is Phase.ALERTING
    st.close()
    with closing(sqlite3.connect(path)) as db:
        db.execute("DELETE FROM outbox WHERE household_id='a' AND template='owner_alert'")
        db.commit()
    before = snapshot(tmp_path)
    with pytest.raises(store.IncompatibleDatabase):
        Store(path).close()
    assert snapshot(tmp_path) == before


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
        assert e.find_token(contact) is None
        with st.reading() as db:
            assert sum(x.kind == "DeliveryHold" for x in ledger.entries(db, "a")) == 1
    finally:
        st.close()
    st = Store(path)
    try:
        e = Engine(st, clock)
        s = e.load("a")[1]
        assert s.phase is Phase.ACTIVE and not s.missed and not s.episode and not s.notice_delivered
        assert e.find_token(family) is None and e.find_token(contact) is None
        assert e.active_token("a", "contact") not in (None, contact)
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
