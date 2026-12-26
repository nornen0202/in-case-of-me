"""An existing file is opened only if it was written in this version's storage format.

The check reads the first bytes of the file itself, so a file that is refused is never
touched, not even by SQLite's own recovery. What a killed process leaves behind (`-wal`,
`-shm`, `-journal`) is no reason to refuse: SQLite repairs that when it opens the file.
"""

from __future__ import annotations

from pathlib import Path

# Raise this whenever a table or the saved state changes in a way older code cannot read.
# It is saved as SQLite's `user_version`, which is 0 in files made before this check existed.
FORMAT = 1
PREPARING = ".icm-initializing"


class IncompatibleDatabase(RuntimeError):
    """The file stays as it is until the operator has looked at it."""


def require(ok, message="The data folder cannot be used as it is."):
    if not ok:
        raise IncompatibleDatabase(message)


def check_existing(path: Path) -> None:
    require(not (path.parent / PREPARING).exists(), "The first preparation of this data folder was not finished.")
    require(path.is_file() and not path.is_symlink(), f"There is no database at {path.name}. Prepare one first.")
    with path.open("rb") as file:
        head = file.read(64)
    require(
        head[:16] == b"SQLite format 3\0" and int.from_bytes(head[60:64], "big") == FORMAT,
        f"{path.name} was not written in storage format {FORMAT}. It was left as it is."
        " Start with a new, empty data folder.",
    )
