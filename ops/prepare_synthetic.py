"""Explicitly prepare a new, private synthetic installation. Never repair a database."""
import os
import sqlite3
from contextlib import closing

from app.settings import Settings
from core import ledger
from core.compat import IncompatibleDatabase, _validate, require
from core.store import DEMO_SCHEMA, SCHEMA, Store


def prepare():
    settings = Settings.from_env()
    root = settings.data_dir
    require(root.name == "icm-data" and root.resolve() == root)
    for name in ("icm", "icm.old"):
        require(not os.path.lexists(root.parent / name))
    if not os.path.lexists(root):
        root.mkdir(mode=0o700)
    require(root.is_dir() and not root.is_symlink() and not any(root.iterdir()))
    if os.name == "posix":
        info = root.stat()
        require(info.st_uid == os.geteuid() and info.st_mode & 0o077 == 0)

    # The guard refuses both files while the marker exists. Never erase a failed attempt.
    marker = root / ".icm-initializing"
    marker.mkdir(mode=0o700)
    require(set(root.iterdir()) == {marker})
    for path, demo in ((settings.demo_database, True), (settings.database, False)):
        with closing(Store(path, disposable=demo, create=True)) as store, store.reading() as db:
            script = SCHEMA + ledger.SCHEMA + (DEMO_SCHEMA if demo else ledger.APPEND_ONLY_TRIGGERS)
            _validate(db, script, demo)
    require(set(root.iterdir()) == {marker, settings.database, settings.demo_database})
    marker.rmdir()


if __name__ == "__main__":
    try:
        prepare()
    except (IncompatibleDatabase, OSError, sqlite3.Error):
        raise SystemExit(2)
