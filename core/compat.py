"""기존 파일은 읽기 전용 검사에서 현재 형식임을 입증해야만 연다."""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from dataclasses import fields
from datetime import datetime, timedelta
from pathlib import Path

from core import ledger
from core.machine import Config, Phase, State


class IncompatibleDatabase(RuntimeError):
    """운영자가 확인할 때까지 이 파일을 그대로 둔다."""


def require(ok):
    if not ok:
        raise IncompatibleDatabase("DB 호환성을 확인할 수 없어 가동을 거부했습니다.")


def _snapshot(path: Path):
    # A failed first start must not expose either file.
    try:
        (path.parent / ".icm-initializing").lstat()
    except FileNotFoundError:
        pass
    else:
        raise IncompatibleDatabase("Initial preparation is incomplete.")

    # immutable 연결은 WAL을 무시하므로 복구가 필요할 수 있는 파일은 먼저 거절한다.
    for suffix in ("-journal", "-wal", "-shm"):
        sidecar = Path(str(path) + suffix)
        try:
            sidecar.lstat()
        except FileNotFoundError:
            continue
        raise IncompatibleDatabase("SQLite 부속 파일이 있어 안전한 검사를 할 수 없습니다.")
    require(not path.is_symlink() and path.is_file())
    info = path.stat()
    require(info.st_size > 0)
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _schema(script):
    # 현재 DDL이 SQLite에 저장되는 형식과 일치해야 한다. 열 이름만 같은 완화된
    # CHECK나 트리거도 허용하지 않는다. 검사 중에는 임시 DDL도 실행하지 않는다.
    expected, statement = [], ""
    for line in script.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            expected.append(statement.strip()[:-1].replace(" IF NOT EXISTS ", " ", 1))
            statement = ""
    require(not statement.strip())
    return sorted(expected)


def _object(text, model):
    def unique(items):
        obj = dict(items)
        require(len(obj) == len(items))
        return obj

    require(isinstance(text, str))
    obj = json.loads(text, object_pairs_hook=unique)
    require(type(obj) is dict and obj.keys() == {f.name for f in fields(model)})
    return obj


def _household(db, key, config_text, profile_text, state_text, source=None):
    # 정상 로더와 동일한 변환 및 Config의 범위 검사를 거친다.
    from core.engine import Profile, _load_config, _load_state

    raw = _object(config_text, Config)
    require(isinstance(key, str) and key and raw["household_id"] == key)
    for f in fields(Config):
        value = raw[f.name]
        if isinstance(f.default, tuple):
            require(type(value) is list and all(type(v) is str and v for v in value))
        elif isinstance(f.default, timedelta):
            require(type(value) in (int, float))
    require(type(raw["missed_cycles_to_alert"]) is int)
    cfg = _load_config(config_text)
    profile = _object(profile_text, Profile)
    require(all(isinstance(profile[k], str) for k in ("owner_name", "contact_name")))
    require(all(isinstance(profile[k], dict) for k in ("family_names", "addresses")))
    require(all(isinstance(v, str) for v in profile["family_names"].values()))
    require(all(isinstance(v, dict) and all(isinstance(a, str) for a in v.values())
                for v in profile["addresses"].values()))

    _object(state_text, State)
    s = _load_state(state_text)
    require(type(s.round) is int and s.round > 0)
    require(type(s.missed) is int and 0 <= s.missed <= cfg.missed_cycles_to_alert)
    require(type(s.notice_delivered) is bool and type(s.answered_this_cycle) is bool)
    require(isinstance(s.episode, str))
    for value in (s.grid_start, s.cycle_ends_at, s.last_tick_at, s.last_seen_at, s.phase_since):
        require(isinstance(value, datetime))
    require(all(t.utcoffset() is not None for t in vars(s).values() if isinstance(t, datetime)))
    if source:
        imports = db.execute("SELECT seq,data FROM ledger WHERE household_id=? AND kind='OfflineImport'", (key,)).fetchall()
        require(len(imports) == 1)
        seq, payload = imports[0]
        receipt = json.loads(payload)
        require(receipt["source"] == source and receipt["profile"] == profile_text)
        require(all(channels == ("inbox",) for channels in
                    (cfg.owner_channels, cfg.contact_channels, cfg.family_channels)))
        require(config_text == receipt["new_config"])
        require(ledger.verify(db, key).ok)
        next_event = db.execute("SELECT kind FROM ledger WHERE household_id=? AND seq=?", (key, seq+1)).fetchone()
        if next_event is None:
            # 구형 잠금 상태에는 소유자 외에 수신자나 발송할 메시지가 없다.
            require(state_text == receipt["locked"] and s.phase is Phase.ACTIVE and not s.missed
                    and not s.episode and not s.notice_delivered and not s.answered_this_cycle)
            require(db.execute("SELECT role,recipient,revoked_at FROM tokens WHERE household_id=?", (key,)).fetchall()
                    == [("owner", "owner", None)])
            for table in ("outbox", "requests", "inbox"):
                require(not db.execute(f"SELECT 1 FROM {table} WHERE household_id=?", (key,)).fetchone())
            return
        require(next_event == ("OwnerReconfirmed",))
    if s.phase is Phase.ACTIVE:
        require(s.missed < cfg.missed_cycles_to_alert and (not s.answered_this_cycle or not s.missed))
        if not s.answered_this_cycle:
            require(s.cycle_ends_at > s.grid_start)
            notice = db.execute(
                "SELECT status FROM outbox WHERE household_id=? AND round=? "
                "AND role='owner' AND recipient='owner' AND template='owner_check_in'", (key, s.round)
            ).fetchall()
            require(notice == [("SENT" if s.notice_delivered else "PENDING",)])
    else:
        require(s.missed == cfg.missed_cycles_to_alert and s.episode and not s.answered_this_cycle)
        require(s.notice_delivered)
    if s.phase in (Phase.ACTIVE, Phase.PAUSED):
        require(s.alerts_since is None and s.alert_started_at is None)
    else:
        require(s.alerts_since is not None)
        if s.alert_started_at is not None:
            require(s.alert_started_at >= s.alerts_since)
            # 01은 유예 시작을 이 경보 회차의 실제 발송 기록과 함께 저장한다.
            episode_round = int(s.episode.split("-", 1)[0])
            require(0 < episode_round <= s.round)
            require(db.execute(
                "SELECT 1 FROM outbox WHERE household_id=? AND round=? AND role='owner' "
                "AND template='owner_alert' AND status='SENT' AND sent_at=? LIMIT 1",
                (key, episode_round, s.alert_started_at.isoformat()),
            ).fetchone() is not None)
    if s.phase in (Phase.AWAITING_CONFIRMATION, Phase.RELEASED):
        require(s.alert_started_at is not None and s.phase_since - s.alert_started_at >= cfg.grace_period)
    require((s.next_alert_at is not None) == (s.phase in (Phase.ALERTING, Phase.AWAITING_CONFIRMATION)))
    require((s.next_reminder_at is not None) == (s.phase is Phase.AWAITING_CONFIRMATION))

    expected = [("owner", "owner"), ("contact", "contact")]
    expected.extend(("member", i) for i in cfg.family_ids)
    if s.phase is Phase.RELEASED:
        expected.extend(("family", i) for i in cfg.family_ids)
    actual = db.execute("SELECT role, recipient FROM tokens WHERE household_id=? AND revoked_at IS NULL", (key,))
    require(Counter(actual) == Counter(expected))
    require(ledger.verify(db, key).ok)
    row = db.execute("SELECT data FROM ledger WHERE household_id=? AND kind!='Delivered' "
                     "ORDER BY seq DESC LIMIT 1", (key,)).fetchone()
    require(row is not None)
    last = json.loads(row[0])
    require((last["phase"], last["round"], last["missed"], last["episode"]) ==
            (s.phase.value, s.round, s.missed, s.episode))


def _validate(db, script, disposable, seal=None):
    require(db.execute("PRAGMA user_version").fetchone() == (2 if seal else 0,))
    if seal:
        digest, count = seal
        require(db.execute("PRAGMA application_id").fetchone() == (int(digest[:7], 16) + 1,))
        if not disposable:
            require(db.execute("SELECT count(*) FROM households").fetchone() == (count,))
            for (token,) in db.execute("SELECT token FROM tokens"):
                require(re.fullmatch(r"v2[.][a-zA-Z0-9_-]{43}", token))
    else:
        require(not db.execute("SELECT 1 FROM ledger WHERE kind='OfflineImport' LIMIT 1").fetchone())
    actual = db.execute("SELECT sql FROM sqlite_schema WHERE sql IS NOT NULL AND name NOT GLOB 'sqlite_*'")
    require(sorted(row[0] for row in actual) == _schema(script))
    require(db.execute("PRAGMA quick_check").fetchall() == [("ok",)])
    require(db.execute("SELECT 1 FROM tokens WHERE typeof(token) != 'text' OR token='' LIMIT 1").fetchone() is None)
    require(db.execute("SELECT 1 FROM outbox WHERE typeof(round)!='integer' OR round<1 "
                       "OR (status='SENT')!=(sent_at IS NOT NULL) LIMIT 1").fetchone() is None)
    for row in db.execute("SELECT id, config, profile, state FROM households"):
        _household(db, *row, source=seal[0] if seal and not disposable else None)
    for table in ("ledger", "tokens", "requests", "inbox", "outbox"):
        require(db.execute(f"SELECT 1 FROM {table} AS t WHERE NOT EXISTS "
                           "(SELECT 1 FROM households WHERE id=t.household_id) LIMIT 1").fetchone() is None)
    if disposable:
        for a, b in (("households", "demo_sessions"), ("demo_sessions", "households")):
            require(db.execute(f"SELECT id FROM {a} EXCEPT SELECT id FROM {b} LIMIT 1").fetchone() is None)
        require(db.execute("SELECT session_id FROM demo_messages EXCEPT SELECT id FROM demo_sessions "
                           "LIMIT 1").fetchone() is None)
        for times in db.execute("SELECT started_at, simulated_now, last_used FROM demo_sessions"):
            require(all(datetime.fromisoformat(v).utcoffset() is not None for v in times))


PUBLISHED = "converted-v2"
STAGING = ".icm-preparing"


def _seal(path):
    require(STAGING not in (s.casefold() for s in path.parts))
    if path.parent.name.casefold() != PUBLISHED:
        return None
    require(path.absolute() == path.resolve(strict=True) and path.stat().st_nlink == 1)
    marker = path.parent / "READY"
    require(marker.is_file() and not marker.is_symlink() and marker.stat().st_size < 100)
    value = marker.read_text(encoding="ascii")
    require(re.fullmatch(r"[0-9a-f]{64} [1-9][0-9]*", value))
    digest, count = value.split()
    return digest, int(count)


def open_existing(path: Path, script: str, disposable: bool):
    """읽기 전용 확인 후 같은 파일만 rw로 연다. 기존 파일에는 DDL을 적용하지 않는다."""
    try:
        seal = _seal(path)
        before = _snapshot(path)
        uri = path.absolute().as_uri()
        probe = sqlite3.connect(uri + "?mode=ro&immutable=1", uri=True, isolation_level=None)
        try:
            probe.execute("PRAGMA trusted_schema=OFF")
            _validate(probe, script, disposable, seal)
        finally:
            probe.close()
        require(_snapshot(path) == before)
        db = sqlite3.connect(uri + "?mode=rw", uri=True, timeout=30,
                             isolation_level=None, check_same_thread=False)
        try:
            require(_snapshot(path) == before)
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("BEGIN")
            _validate(db, script, disposable, seal)
            require(_seal(path) == seal)
            db.execute("ROLLBACK")
            # 연결 단위 설정만 원래 수준으로 맞춘다. 기존 파일의 저널 모드는 바꾸지 않는다.
            db.execute("PRAGMA synchronous = NORMAL" if disposable else "PRAGMA synchronous = FULL")
            return db
        except BaseException:
            db.close()
            raise
    except IncompatibleDatabase:
        raise
    except (sqlite3.Error, OSError, TypeError, ValueError, KeyError, OverflowError, RecursionError):
        raise IncompatibleDatabase("DB 구조나 상태를 읽을 수 없어 가동을 거부했습니다.") from None
