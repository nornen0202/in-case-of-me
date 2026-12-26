"""Offline first start. Never call the deployment client."""
from contextlib import closing
from pathlib import Path

import pytest

from app.settings import Settings
from core.clock import SystemClock
from core.compat import IncompatibleDatabase
from core.engine import Engine
from core.store import Store
from ops.deploy import setup_script
from ops.prepare_synthetic import prepare


@pytest.fixture
def target(tmp_path, monkeypatch):
    root = tmp_path / "icm-data"
    monkeypatch.setenv("ICM_DATA_DIR", str(root))
    monkeypatch.setenv("ICM_BASE_URL", "http://example.invalid")
    return root


def test_bootstrap_is_explicit():
    assert "ops.prepare_synthetic" not in setup_script()
    script = setup_script(fresh_synthetic=True)
    assert script.count("ops.prepare_synthetic") == 1
    assert "ICM_DATA_DIR=/home/sprite/icm-data " in script
    assert script.index("ops.prepare_synthetic") < script.index("mv /home/sprite/icm.new /home/sprite/icm")


@pytest.mark.parametrize("empty", [False, True])
def test_new_synthetic_only(target, empty):
    if empty:
        target.mkdir(mode=0o700)
    prepare()
    settings = Settings.from_env()
    assert set(target.iterdir()) == {settings.database, settings.demo_database}
    Store(settings.demo_database, disposable=True).close()
    with closing(Store(settings.database)) as store:
        assert Engine(store, SystemClock()).household_ids() == ["winters"]
    before = {p: p.read_bytes() for p in target.iterdir()}
    with pytest.raises(IncompatibleDatabase):
        prepare()
    assert before == {p: p.read_bytes() for p in target.iterdir()}


@pytest.mark.parametrize("name", ["icm.sqlite", "demo.sqlite", "icm.sqlite-wal", ".icm-initializing", "unknown"])
def test_no_repair(target, name):
    target.mkdir(mode=0o700)
    (target / name).write_bytes(b"retain")
    with pytest.raises(IncompatibleDatabase):
        prepare()
    assert {p.name: p.read_bytes() for p in target.iterdir()} == {name: b"retain"}


def test_crash_before_publication_locks_both_files(target, monkeypatch):
    original = Path.rmdir

    def interrupted(path):
        if path == target / ".icm-initializing":
            raise OSError("interrupted")
        return original(path)

    with monkeypatch.context() as m:
        m.setattr(Path, "rmdir", interrupted)
        with pytest.raises(OSError):
            prepare()
    for name, demo in (("icm.sqlite", False), ("demo.sqlite", True)):
        path = target / name
        assert path.is_file()
        with pytest.raises(IncompatibleDatabase):
            Store(path, disposable=demo)
    with pytest.raises(IncompatibleDatabase):
        prepare()


@pytest.mark.parametrize("value", [None, "", "icm-data"])
def test_no_implicit_path(target, monkeypatch, value):
    if value is None:
        monkeypatch.delenv("ICM_DATA_DIR")
    else:
        monkeypatch.setenv("ICM_DATA_DIR", value)
    with pytest.raises(IncompatibleDatabase):
        prepare()
    assert not target.exists()
