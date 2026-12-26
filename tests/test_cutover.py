"""공식 367a710 소스만 git에서 읽고 임시 폴더에 새 합성 자료를 만든다."""
import hashlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import zipfile
from contextlib import closing
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import manage
from app.main import create_app
from app.settings import Settings
from core import ledger
from core.clock import SimulatedClock, SystemClock
from core.engine import Engine
from core.machine import ContactConfirm, Phase
from core.outbox import Dispatcher, Inbox
from core.replay import Replay
from core.store import IncompatibleDatabase, Store

pytestmark = pytest.mark.skipif(sys.platform != "win32" or sys.version_info < (3, 13),
                                reason="배타 파일 핸들과 비공개 ACL을 지원하는 Windows 전용")
REV = "367a7100092007a7ad3baa00ed1a47eb1eb557ef"

OLD = """
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
sys.path.insert(0, str(Path.cwd()))
from app.main import create_app
from app.settings import Settings
from core.clock import SimulatedClock
from core.engine import Engine, Profile
from core.machine import Config, ContactConfirm, ContactDeny, OwnerCheckIn, Tick
from core.outbox import Dispatcher
from core.store import Store
from fastapi.testclient import TestClient
import core.engine, app.main
assert all(Path(m.__file__).resolve().is_relative_to(Path.cwd()) for m in [core.engine, app.main])
settings = Settings(data_dir=Path(sys.argv[1]))
clock = SimulatedClock(datetime(2023,1,1,tzinfo=timezone.utc))
db = Store(settings.database)
e = Engine(db, clock)
class Local:
    accepts_idempotency_key = True
    def deliver(self, message): pass
if sys.argv[2] == "create":
    for ident in ("released", "active", "waiting", "alert", "paused", "returned"):
        clock = SimulatedClock(datetime(2023,1,1,tzinfo=timezone.utc))
        e = Engine(db, clock)
        e.enrol(Config(household_id=ident), Profile("Test","Other",{"family-1":"Sample"},
                {"owner":{"email":"example@example.invalid"}}))
        Dispatcher(db, clock, {"push":Local()}).run_once(ident)
        for days in [7,7,7,3][:{"active":2,"alert":3}.get(ident,4)]:
            clock.advance(timedelta(days=days))
            e.handle(ident,Tick())
        if ident in ("released","returned"):
            e.handle(ident, ContactConfirm())
        if ident == "returned":
            e.handle(ident, OwnerCheckIn())
        if ident == "paused":
            e.handle(ident, ContactDeny())
family = e.active_token("released","family-1")
assert family
db.close()
with TestClient(create_app(settings, clock=clock), follow_redirects=False) as client:
    assert client.get("/f/"+family).status_code == 200
    assert client.get("/demo").status_code == 200
print("legacy-family-200")
"""


def run_old(code, folder, mode):
    result = subprocess.run([sys.executable, "-I", "-B", "-c", OLD, str(folder), mode],
                            cwd=code, capture_output=True, timeout=80)
    assert result.returncode == 0, result.stderr.decode(errors="replace")[-600:]
    assert b"legacy-family-200" in result.stdout


@pytest.fixture(scope="session")
def official(tmp_path_factory):
    work = tmp_path_factory.mktemp("legacy-source")
    repo = os.environ.get("ICM_TEST_HISTORY", str(Path(__file__).parents[1]))
    # 이 목록 밖의 자료와 운영 설정은 읽지 않는다.
    files = ["core/" + n + ".py" for n in ("__init__", "machine", "clock", "store", "engine", "ledger", "outbox")]
    files += ["app/" + n + ".py" for n in ("__init__", "main", "settings", "messages")]
    files += ["app/templates/base.html", "app/templates/family.html", "app/templates/demo.html",
              "demo/__init__.py", "demo/sessions.py", "binder/__init__.py", "binder/documents.py"]
    archive = subprocess.check_output(["git", "-C", repo, "archive", "--format=zip", REV, "--", *files])
    with zipfile.ZipFile(io.BytesIO(archive)) as z:
        for name in files:
            dest = work / name
            dest.parent.mkdir(exist_ok=True, parents=True)
            dest.write_bytes(z.read(name))
    (work / "app/static").mkdir()
    (work / "demo/binder").mkdir()
    (work / "demo/binder/01-first-things-to-do.md").write_text("# Example\n\nSynthetic only.")
    source = work / "sample"
    source.mkdir(mode=0o700)
    run_old(work, source, "create")
    return work


@pytest.fixture
def pair(tmp_path, official, monkeypatch):
    monkeypatch.setattr("app.main.DEMO_BINDER", official / "demo/binder")
    base = tmp_path / "private"
    base.mkdir(mode=0o700)
    old = base / "legacy"
    old.mkdir(mode=0o700)
    path = old / "icm.sqlite"
    shutil.copyfile(official / "sample/icm.sqlite", path)
    return path, base / "converted-v2"


def fingerprint(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def convert(pair, **kw):
    from core.offline import convert
    src, dst = pair
    return convert(src, dst, expected=kw.pop("expected", fingerprint(src)),
                   stopped=kw.pop("stopped", True), blocked=kw.pop("blocked", True), **kw)


def test_offline_cutover(pair, official, monkeypatch, capsys):
    src, dst = pair
    before = src.read_bytes()
    with closing(sqlite3.connect(src)) as db:
        prior = list(db.execute("SELECT * FROM ledger ORDER BY household_id,seq"))
        old = list(db.execute("SELECT role,token FROM tokens"))
        rows = list(db.execute("SELECT id,config,profile,state FROM households"))
        messages = list(db.execute("SELECT * FROM outbox ORDER BY position"))
    assert messages and old and prior
    from app import convert as cli
    args = ["convert", str(src), str(dst), "--sha256", fingerprint(src),
            "--old-service-stopped", "--old-links-blocked"]
    monkeypatch.setattr(sys, "argv", args)
    assert cli.main() == 0
    output = capsys.readouterr().out
    assert all(token not in output for _,token in old)
    assert src.read_bytes() == before
    monkeypatch.setenv("ICM_DATA_DIR", str(dst))
    settings = Settings.from_env()
    assert settings.database.parent == dst
    st = Store(settings.database)
    with st.reading() as db:
        assert db.execute("SELECT COUNT(*) FROM outbox").fetchone() == (0,)
        assert db.execute("SELECT COUNT(*) FROM tokens WHERE role!='owner'").fetchone() == (0,)
        for key, config, profile, state in rows:
            assert ledger.verify(db, key).ok
            assert list(db.execute("SELECT * FROM ledger WHERE household_id=? ORDER BY seq", (key,)))[:-1] == [
                r for r in prior if r[0] == key]
            entry = ledger.entries(db, key)[-1]
            assert entry.kind == "OfflineImport" and entry.data["source"] == fingerprint(src)
            assert entry.data["state"] == state and entry.data["config"] == config
            assert entry.data["profile"] == profile
            assert entry.data["outbox"] == [list(r) for r in messages if r[2] == key]
            assert db.execute("SELECT profile FROM households WHERE id=?", (key,)).fetchone() == (profile,)
    e = Engine(st, SystemClock())
    owner = e.active_token("released","owner")
    assert owner and all(e.find_token(token) is None for _,token in old)
    st.close()
    for cmd in ("status","tick","links"):
        monkeypatch.setattr(sys, "argv", ["manage",cmd])
        assert manage.main() == 0
        text = capsys.readouterr().out
        if cmd == "links":
            assert owner in text and "/c/" not in text
        else:
            assert text.count("LOCKED_PENDING_OWNER") == len(rows)
    st = Store(settings.database)
    clock = SimulatedClock(SystemClock().now() + timedelta(days=70))
    e = Engine(st, clock)
    for key in e.household_ids():
        assert e.load(key)[1].phase is Phase.ACTIVE and e.load(key)[1].missed == 0
        with pytest.raises(ValueError):
            Replay(e, key).tick_until(clock.now(), lambda: None)
        assert Dispatcher(e, {"inbox": Inbox(e)}).run_once(key).sent == ()
    with st.reading() as db:
        assert db.execute("SELECT COUNT(*) FROM outbox").fetchone() == (0,)
    st.close()
    with pytest.raises(IncompatibleDatabase):
        convert(pair)
    assert src.read_bytes() == before
    copy = dst.parent.parent / "restore"
    copy.mkdir(mode=0o700)
    restored = copy / dst.name
    shutil.copytree(dst, restored)
    for folder in (restored, dst):
        with TestClient(create_app(Settings(data_dir=folder),clock=clock),follow_redirects=False) as c:
            assert c.get("/healthz").status_code == 200
            with closing(sqlite3.connect(official / "sample/demo.sqlite")) as fixture:
                sid = fixture.execute("SELECT id FROM demo_sessions LIMIT 1").fetchone()[0]
            c.cookies.set("icm_demo", sid, path="/demo")
            assert c.get("/demo/binder").status_code == 409
            assert c.get("/demo").status_code == 200
            for role, token in old:
                prefix = {"family":"f","owner":"o","contact":"c"}[role]
                assert c.get("/"+prefix+"/"+token).status_code == 404
            assert c.get("/o/"+owner).status_code == 200
            assert "잠긴 상태" in c.get("/o/"+owner+"?done=1").text
            assert c.post("/o/"+owner).status_code == 303
        st = Store(folder / "icm.sqlite")
        e = Engine(st,clock)
        assert e.active_token("released", "contact")
        assert all(e.find_token(t) is None for _,t in old)
        st.close()
    st = Store(settings.database)
    e = Engine(st,clock)
    dispatch = Dispatcher(e, {"inbox":Inbox(e)})
    Replay(e,"released").tick_until(clock.now()+timedelta(days=31), lambda: dispatch.run_once("released"))
    e.handle("released", ContactConfirm(e.load("released")[1].episode))
    new = e.active_token("released","family-1","family")
    assert new and all(new != t for _,t in old)
    st.close()
    with TestClient(create_app(settings,clock=clock),follow_redirects=False) as c:
        assert c.get("/f/"+new).status_code == 200
        assert c.post("/o/"+owner).status_code == 303
        assert c.get("/f/"+new).status_code == 404
    st = Store(settings.database)
    e = Engine(st,clock)
    assert e.find_token(new) is None and all(e.find_token(t) is None for _,t in old)
    st.close()
    separate = copy / "separate"
    separate.mkdir(mode=0o700)
    shutil.copyfile(src, separate/"icm.sqlite")
    run_old(official, separate, "read")
    assert src.read_bytes() == before


@pytest.mark.parametrize("reason", [
    "never_stopped", "unblocked", "digest", "alias", "overlap", "different_name", "preexisting",
    "hardlink", "journal", "shm", "wal", "reader", "writer", "dispatch", "public", "in_progress",
])
def test_preconditions_preserve_source(pair, reason, monkeypatch):
    src, dst = pair
    before = src.read_bytes()
    kwargs = {}
    held = None
    target = dst
    if reason == "never_stopped":
        kwargs["stopped"] = False
    elif reason == "unblocked":
        kwargs["blocked"] = False
    elif reason == "digest":
        kwargs["expected"] = "0"*64
    elif reason == "alias":
        target = src
    elif reason == "overlap":
        target = src.parent / "converted-v2"
    elif reason == "different_name":
        target = dst.with_name("other")
    elif reason == "preexisting":
        dst.mkdir()
        (dst/"sentinel").write_bytes(b"keep")
    elif reason == "hardlink":
        (src.parent / "alias").hardlink_to(src)
    elif reason in ("journal","shm","wal"):
        Path(str(src)+"-"+reason).write_bytes(b"preserve")
    elif reason in ("reader","writer"):
        held = sqlite3.connect(src)
        held.execute("BEGIN IMMEDIATE" if reason=="writer" else "BEGIN")
        held.execute("SELECT 1 FROM households").fetchone()
    elif reason == "dispatch":
        held = sqlite3.connect(str(src)+".dispatch.sqlite")
        held.execute("BEGIN EXCLUSIVE")
    elif reason == "public":
        # 소유권 검사 거부 시 쓰기 단계로 넘어가지 않는지 본다.
        from core import offline
        original = offline._private
        def unauthorized(path):
            if path == src:
                raise IncompatibleDatabase()
            original(path)
        monkeypatch.setattr(offline, "_private", unauthorized)
    else:
        (dst.parent/".icm-preparing").mkdir(mode=0o700)
    files = {p: p.read_bytes() for p in src.parent.iterdir()
             if p.is_file() and "dispatch" not in p.name}
    try:
        with pytest.raises(IncompatibleDatabase):
            convert((src,target), **kwargs)
        assert src.read_bytes() == before and all(p.read_bytes()==b for p,b in files.items())
        if reason == "preexisting":
            assert (dst/"sentinel").read_bytes() == b"keep"
        else:
            assert not dst.exists()
        if reason != "in_progress":
            assert not (dst.parent/".icm-preparing").exists()
    finally:
        if held:
            held.close()


@pytest.mark.parametrize("bad", [
    "version","ddl","ledger","wrong_role","no_owner","profile","unknown_phase","round","time",
    "issued","foreign","family","outbox","position","missing_record","tampered","empty","wrong_config",
])
def test_incomplete_or_ambiguous_cannot_prepare(pair, bad):
    src, dst = pair
    sql = {
        "version":"PRAGMA user_version=10",
        "ddl":"ALTER TABLE tokens ADD COLUMN unrecognized INTEGER",
        "ledger":"DROP TRIGGER ledger_no_update; UPDATE ledger SET hash='broken' WHERE seq=1;"
                 "CREATE TRIGGER ledger_no_update BEFORE UPDATE ON ledger "
                 "BEGIN SELECT RAISE(ABORT, 'the ledger is append-only'); END;",
        "wrong_role":"UPDATE tokens SET role='owner' WHERE role='contact'",
        "no_owner":"DELETE FROM tokens WHERE household_id='active' AND role='owner'",
        "profile":"UPDATE households SET profile='{}' WHERE id='active'",
        "issued":"UPDATE tokens SET issued_at='invalid' WHERE role='contact'",
        "foreign":"UPDATE outbox SET household_id='ghost' WHERE position=1",
        "family":"UPDATE tokens SET revoked_at=NULL WHERE household_id='returned' AND role='family'",
        "outbox":"UPDATE outbox SET role='family' WHERE position=1",
        "position":"UPDATE outbox SET position=-1 WHERE position=1",
        "missing_record":"DELETE FROM outbox WHERE position=1",
        "empty":"DELETE FROM households",
        "wrong_config":"UPDATE households SET config='{}' WHERE id='waiting'",
    }
    if bad == "tampered":
        data = bytearray(src.read_bytes())
        data[100] = 0
        src.write_bytes(data)
    else:
        with closing(sqlite3.connect(src)) as db:
            if bad in sql:
                db.executescript(sql[bad])
            else:
                state = json.loads(db.execute("SELECT state FROM households WHERE id='released'").fetchone()[0])
                if bad == "round":
                    del state["round"]
                elif bad == "time":
                    state["phase_since"] = None
                else:
                    state["phase"] = "OTHER"
                db.execute("UPDATE households SET state=? WHERE id='released'",(json.dumps(state),))
                db.commit()
    before = src.read_bytes()
    with pytest.raises(IncompatibleDatabase):
        convert(pair)
    assert src.read_bytes()==before and not dst.exists()
    assert not (dst.parent/".icm-preparing").exists()


@pytest.mark.parametrize("point", ["write", "verify", "publish", "collision"])
def test_interrupt_does_not_publish_or_allow_staging(pair,monkeypatch,point):
    from core import offline
    src, dst = pair
    stage = dst.parent/".icm-preparing"
    before = src.read_bytes()
    def fail(*args):
        raise OSError("synthetic interruption")
    original = offline._publish
    def collision(stage, target):
        target.mkdir()
        (target/"other").write_bytes(b"owned")
        original(stage, target)
    if point == "collision":
        monkeypatch.setattr(offline, "_publish", collision)
    else:
        monkeypatch.setattr(offline, {"write":"_populate", "verify":"_verify", "publish":"_publish"}[point], fail)
    with pytest.raises(IncompatibleDatabase):
        convert(pair)
    assert src.read_bytes()==before and stage.is_dir()
    if point == "collision":
        assert (dst/"other").read_bytes()==b"owned" and not (dst/"icm.sqlite").exists()
    else:
        assert not dst.exists()
    with pytest.raises(IncompatibleDatabase):
        create_app(Settings(data_dir=stage))
    with pytest.raises(IncompatibleDatabase):
        convert(pair)


@pytest.mark.parametrize("mode", ["old", "missing", "partial", "other_current", "mixed", "marker"])
def test_no_rollback_on_restore_or_misrouting(pair, monkeypatch, mode):
    src,dst = pair
    convert(pair)
    restore = dst.parent.parent/"restore"/"converted-v2"
    restore.mkdir(parents=True)
    for name in ("READY","demo.sqlite","icm.sqlite"):
        if mode == "marker" and name=="READY":
            continue
        if name == "icm.sqlite":
            if mode == "old":
                shutil.copyfile(src,restore/name)
                continue
            if mode == "missing":
                continue
            if mode == "other_current":
                blank = restore.parent/"synthetic.sqlite"
                Store(blank,create=True).close()
                shutil.copyfile(blank,restore/name)
                continue
        shutil.copyfile(dst/name,restore/name)
    if mode=="partial":
        with closing(sqlite3.connect(restore/"icm.sqlite")) as db:
            db.execute("DELETE FROM tokens WHERE role='owner'")
            db.commit()
    if mode=="mixed":
        (restore/"READY").write_text("a"*64+" 6",encoding="ascii")
    before = {p.name:p.read_bytes() for p in restore.iterdir()}
    monkeypatch.setenv("ICM_DATA_DIR",str(restore))
    with pytest.raises(IncompatibleDatabase):
        create_app()
    for cmd in ("tick","status","links","init"):
        monkeypatch.setattr(sys,"argv",["manage",cmd]+(["not-read.json"] if cmd=="init" else []))
        assert manage.main()==2
    assert {p.name:p.read_bytes() for p in restore.iterdir()} == before


def test_absent_env_does_not_scan_old_location(monkeypatch):
    monkeypatch.delenv("ICM_DATA_DIR",raising=False)
    with pytest.raises(IncompatibleDatabase):
        create_app()
    monkeypatch.setattr(sys,"argv",["manage","tick"])
    assert manage.main()==2


def test_locked_clock_and_rollback_reject_before_actions(pair):
    from core.machine import OwnerCheckIn
    convert(pair)
    st = Store(pair[1]/"icm.sqlite")
    try:
        e = Engine(st,SystemClock())
        earlier = e.load("released")[1].last_seen_at - timedelta(seconds=1)
        e = Engine(st,SimulatedClock(earlier))
        with pytest.raises(ValueError):
            e.handle("released",OwnerCheckIn())
        assert e.awaiting_owner("released")
        assert not e.active_token("released","contact")
        with st.reading() as db:
            assert db.execute("SELECT count(*) FROM outbox").fetchone() == (0,)
    finally:
        st.close()


def test_cli_cannot_retry_or_initialize_on_converted_files(pair, monkeypatch, capsys):
    from app import convert as cli
    src,dst = pair
    convert(pair)
    files = {p.name:fingerprint(p) for p in dst.iterdir()}
    monkeypatch.setattr(sys,"argv",["convert",str(src),str(dst),"--sha256",fingerprint(src),
                                     "--old-service-stopped","--old-links-blocked"])
    assert cli.main() == 2
    monkeypatch.setenv("ICM_DATA_DIR",str(dst))
    monkeypatch.setattr(sys,"argv",["manage","init","never-read.json"])
    assert manage.main() == 2
    assert not capsys.readouterr().out
    assert files == {p.name:fingerprint(p) for p in dst.iterdir()}


def test_source_while_dispatch_recovering(pair):
    src,dst = pair
    sidecar = Path(str(src)+".dispatch.sqlite-journal")
    sidecar.write_bytes(b"synthetic recovery")
    before = src.read_bytes()
    with pytest.raises(IncompatibleDatabase):
        convert(pair)
    assert src.read_bytes()==before and sidecar.read_bytes()==b"synthetic recovery"
    assert not dst.exists() and not (dst.parent/".icm-preparing").exists()


def test_target_integrity_verified_after_close(pair, monkeypatch):
    from core import offline
    original = offline._populate
    def damaged(folder,*args):
        original(folder,*args)
        with closing(sqlite3.connect(folder/"icm.sqlite")) as db:
            db.execute("UPDATE households SET profile='{}'")
            db.commit()
    monkeypatch.setattr(offline,"_populate",damaged)
    src,dst=pair
    before=src.read_bytes()
    with pytest.raises(IncompatibleDatabase):
        convert(pair)
    assert not dst.exists() and src.read_bytes()==before
