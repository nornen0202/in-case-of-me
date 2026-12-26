"""정지·차단이 확인된 367a710 사본을 Windows 로컬의 새 비공개 경로에만 게시한다."""
from __future__ import annotations

import ctypes
import hashlib
import os
import re
import sqlite3
import stat
import sys
from contextlib import ExitStack, closing
from dataclasses import replace
from pathlib import Path

from core import ledger, machine
from core.clock import SystemClock
from core.compat import IncompatibleDatabase, PUBLISHED, STAGING, _snapshot, _validate, require
from core.engine import _dump_config, _dump_state, _issue_token
from core.legacy import inspect_source
from core.store import DEMO_SCHEMA, SCHEMA, Store


def _private(path: Path):
    """현재 사용자 소유, 소유자·시스템·로컬 관리자만 허용하는 제한된 DACL."""
    from ctypes import byref, c_void_p, c_wchar_p

    adv, kernel = ctypes.windll.advapi32, ctypes.windll.kernel32
    descriptor, owner = c_void_p(), c_void_p()
    require(adv.GetNamedSecurityInfoW(str(path), 1, 5, byref(owner), None, None, None, byref(descriptor)) == 0)
    text = c_wchar_p()
    try:
        # GetCurrentProcessToken 의사 핸들로 로컬 소유자 SID의 일치 여부만 확인한다.
        buf, size = ctypes.create_string_buffer(256), ctypes.c_ulong()
        require(adv.GetTokenInformation(c_void_p(-4), 1, buf, len(buf), byref(size)))
        require(owner.value and adv.EqualSid(owner, c_void_p.from_buffer(buf)))
        require(adv.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            descriptor, 1, 4, byref(text), None))
        require(re.fullmatch(r"D:[PAI]*(?:\(A;[A-Z]*;FA;;;(?:OW|SY|BA)\))+", text.value))
    finally:
        if text:
            kernel.LocalFree(text)
        kernel.LocalFree(descriptor)


def _exclusive(path):
    """공유 모드 0. 기존 조회자·작성자가 있으면 원본 핸들을 얻지 못한다."""
    import msvcrt

    kernel = ctypes.windll.kernel32
    open_file = kernel.CreateFileW
    open_file.restype = ctypes.c_void_p
    handle = open_file(str(path), 0x80000000, 0, None, 3, 0x00200000, None)
    require(handle != ctypes.c_void_p(-1).value)
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_BINARY | os.O_RDONLY)
    except BaseException:
        kernel.CloseHandle(ctypes.c_void_p(handle))
        raise
    return os.fdopen(fd, "rb")


def _paths(src, dst):
    require(sys.platform == "win32" and sys.version_info >= (3, 13))
    require(src.is_absolute() and dst.is_absolute() and src.name == "icm.sqlite")
    require(src.parent.name == "legacy" and dst.name == PUBLISHED)
    root = src.parent.parent
    require(root == dst.parent and root.parent != root and ".." not in src.parts + dst.parts)
    require(re.fullmatch("[a-zA-Z]:", root.drive) and ctypes.windll.kernel32.GetDriveTypeW(root.anchor) == 3)
    require(src.resolve(strict=True) == src and dst.resolve() == dst)
    for p in (src, *src.parents):
        require(not p.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    for p in (root, src.parent, src):
        _private(p)
    require(src.stat().st_nlink == 1 and 100 <= src.stat().st_size <= 64 * 1024**2)
    require(not os.path.lexists(dst))
    return root / STAGING


def _populate(folder, records, digest, now):
    for demo, name in ((False, "icm.sqlite"), (True, "demo.sqlite")):
        path = folder / name
        with closing(Store(path, create=True, disposable=demo)) as store, store.transaction() as db:
            db.execute("PRAGMA user_version=2")
            db.execute(f"PRAGMA application_id={int(digest[:7], 16)+1}")
            if demo:
                continue  # 전환 전 체험 세션은 열거나 복사하지 않는다.
            for r in records:
                cfg = machine.Config(household_id=r.key, family_ids=r.ids)
                first, _ = machine.start(cfg, now)
                locked = _dump_state(replace(first, round=r.old_round+1))
                new_config = _dump_config(cfg)
                db.execute("INSERT INTO households VALUES (?,?,?,?)", (r.key, new_config, r.profile, locked))
                db.executemany("INSERT INTO ledger VALUES (?,?,?,?,?,?,?)", r.rows)
                _issue_token(db, r.key, "owner", "owner", now)
                ledger.append(db, r.key, now, "OfflineImport", dict(
                    source=digest, config=r.config, profile=r.profile, state=r.state, outbox=r.outbox,
                    new_config=new_config, locked=locked, phase="ACTIVE", round=r.old_round+1,
                    episode="", missed=0, actions=[]))


def _verify(folder, records, digest):
    for demo, name in ((False, "icm.sqlite"), (True, "demo.sqlite")):
        path = folder / name
        _private(path)
        _snapshot(path)
        with closing(sqlite3.connect(path.as_uri()+"?mode=ro&immutable=1", uri=True)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            script = SCHEMA + ledger.SCHEMA + (DEMO_SCHEMA if demo else ledger.APPEND_ONLY_TRIGGERS)
            _validate(db, script, demo, (digest, len(records)))
            require(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)])
            if demo:
                require(db.execute("SELECT count(*) FROM demo_sessions").fetchone() == (0,))
                continue
            for r in records:
                rows = list(db.execute("SELECT * FROM ledger WHERE household_id=? ORDER BY seq", (r.key,)))
                require(rows[:-1] == r.rows and rows[-1][3] == "OfflineImport")
                entry = ledger.entries(db, r.key)[-1].data
                require((entry["profile"], entry["config"], entry["state"]) == (r.profile, r.config, r.state))
                require(entry["outbox"] == [list(row) for row in r.outbox])


def _publish(stage, target):
    # Windows rename은 기존 경로를 대체하지 않는다. 같은 부모 안에서 한 번만 공개한다.
    os.rename(stage, target)


def convert(src: Path, dst: Path, *, expected: str, stopped: bool, blocked: bool):
    try:
        require(stopped is True and blocked is True and re.fullmatch("[0-9a-f]{64}", expected))
        stage = _paths(src, dst)
        require(not os.path.lexists(stage))
        before = _snapshot(src)
        with ExitStack() as stack:
            f = stack.enter_context(_exclusive(src))
            require(os.path.samestat(os.fstat(f.fileno()), src.stat()))
            gate = Path(str(src)+".dispatch.sqlite")
            for suffix in ("-journal", "-shm", "-wal"):
                require(not os.path.lexists(str(gate) + suffix))
            if os.path.lexists(gate):
                require(gate.is_file() and gate.stat().st_nlink == 1 and not gate.is_symlink())
                _private(gate)
                stack.enter_context(_exclusive(gate))
            raw = f.read(64 * 1024**2 + 1)
            require(len(raw) == before[2] and hashlib.sha256(raw).hexdigest() == expected)
            require(raw[:16] == b"SQLite format 3\x00" and raw[18:20] == b"\x01\x01")
            now = SystemClock().now()
            with closing(sqlite3.connect(":memory:")) as db:
                db.deserialize(raw)
                records = inspect_source(db, now)
            # 여기까지 대상 파일과 디렉터리를 만들지 않는다.
            stage.mkdir(mode=0o700)
            _private(stage)
            _populate(stage, records, expected, now)
            _verify(stage, records, expected)
            with (stage/"READY").open("x", encoding="ascii") as marker:
                marker.write(f"{expected} {len(records)}")
                marker.flush()
                os.fsync(marker.fileno())
            _private(stage/"READY")
            require((stage/"READY").read_text(encoding="ascii") == f"{expected} {len(records)}")
            require({p.name for p in stage.iterdir()} == {"icm.sqlite", "demo.sqlite", "READY"})
            require(_paths(src, dst) == stage and _snapshot(src) == before)
            f.seek(0)
            require(hashlib.sha256(f.read(len(raw)+1)).hexdigest() == expected)
            _publish(stage, dst)
    except IncompatibleDatabase:
        raise
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, OverflowError, RecursionError, AttributeError):
        raise IncompatibleDatabase("전환 거부. 원본과 미완성 사본을 격리해 확인하세요.") from None
