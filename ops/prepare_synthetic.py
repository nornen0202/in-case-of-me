"""The one command that prepares a new, empty data folder with the synthetic household.

    ICM_DATA_DIR=/home/sprite/icm-data python -m ops.prepare_synthetic

It never repairs or replaces anything. It prints no links: `python -m app.manage links` does.
"""

import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from app.manage import init
from app.settings import Settings
from core.clock import SystemClock
from core.compat import PREPARING, IncompatibleDatabase, require
from core.engine import Engine
from core.store import Store

HOUSEHOLD = Path(__file__).parent / "household.example.json"


def prepare():
    settings = Settings.from_env()
    root = settings.data_dir
    require(root.name == "icm-data" and root.resolve() == root, "ICM_DATA_DIR has to be a real folder named icm-data.")
    for name in ("icm", "icm.old"):
        require(not os.path.lexists(root.parent / name), "An installation is already here.")
    if not os.path.lexists(root):
        root.mkdir(mode=0o700)
    require(root.is_dir() and not root.is_symlink() and not any(root.iterdir()), "The data folder is not empty.")
    if os.name == "posix":
        info = root.stat()
        require(info.st_uid == os.geteuid() and info.st_mode & 0o077 == 0, "The data folder is open to others.")

    # Neither file opens while the marker exists. A failed attempt is left for the operator.
    marker = root / PREPARING
    marker.mkdir(mode=0o700)
    Store(settings.demo_database, disposable=True, create=True).close()
    with closing(Store(settings.database, create=True)) as store:
        init(Engine(store, SystemClock()), HOUSEHOLD)
    marker.rmdir()


if __name__ == "__main__":
    try:
        prepare()
    except (IncompatibleDatabase, OSError, sqlite3.Error) as exc:
        print(exc if isinstance(exc, IncompatibleDatabase) else type(exc).__name__, file=sys.stderr)
        raise SystemExit(2)
