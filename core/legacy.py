"""367a710 전용 검증. 발송과 권한 변경을 실행하지 않고 당시 이벤트를 대조한다."""
from __future__ import annotations

import json
import re
from dataclasses import asdict
from datetime import datetime, timedelta
from types import SimpleNamespace

from core import ledger, legacy_367a710 as old
from core.compat import _object, _schema, require
from core.engine import Profile, _dump_config, _dump_state

# 367a710:core/store.py의 SCHEMA. user_version=0만으로 버전을 추정하지 않는다.
DDL = """
CREATE TABLE IF NOT EXISTS households (
    id TEXT PRIMARY KEY,
    config TEXT NOT NULL,
    profile TEXT NOT NULL,
    state TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS outbox (
    position INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL UNIQUE,
    household_id TEXT NOT NULL,
    channel TEXT NOT NULL,
    role TEXT NOT NULL,
    recipient TEXT NOT NULL,
    template TEXT NOT NULL,
    created_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING', 'SENT', 'CANCELLED')),
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    sent_at TEXT
);
CREATE INDEX IF NOT EXISTS outbox_by_status ON outbox (household_id, status);
CREATE TABLE IF NOT EXISTS tokens (
    token TEXT PRIMARY KEY,
    household_id TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('owner', 'contact', 'family')),
    recipient TEXT NOT NULL,
    issued_at TEXT NOT NULL,
    revoked_at TEXT
);
CREATE INDEX IF NOT EXISTS tokens_by_household ON tokens (household_id, role);
"""


def _time(s):
    stamp = datetime.fromisoformat(s)
    require(stamp.utcoffset() == timedelta(0) and stamp.isoformat() == s)
    return stamp


def _validate_profile(text, ids):
    p = _object(text, Profile)
    require(all(type(p[k]) is str and p[k].strip() for k in ("owner_name", "contact_name")))
    family, addresses = p["family_names"], p["addresses"]
    require(type(family) is dict and set(family) <= set(ids))
    require(all(type(v) is str and v.strip() for v in family.values()))
    require(type(addresses) is dict and set(addresses) <= {"owner", "contact", *ids})
    for row in addresses.values():
        require(type(row) is dict and all(type(a) is str and a for a in row.values()))


def _history(db, cfg, state_text, now):
    key = cfg.household_id
    require(ledger.verify(db, key).ok)
    rows = list(db.execute("SELECT * FROM ledger WHERE household_id=? ORDER BY seq", (key,)))
    require(rows and rows[0][3] == "Enrolled")
    events = {"OwnerCheckIn": old.OwnerCheckIn, "Tick": old.Tick,
              "ContactConfirm": old.ContactConfirm, "ContactDeny": old.ContactDeny}
    tokens = [["owner", "owner", rows[0][2], None], ["contact", "contact", rows[0][2], None]]
    messages = {}
    prev = _time(rows[0][2])
    for _, seq, at, kind, text, _, _ in rows:
        stamp = _time(at)
        require(prev <= stamp <= now)
        prev = stamp
        if kind == "Delivered":
            data = json.loads(text)
            item = messages[data["key"]]
            require(text == json.dumps({"key": data["key"]}, separators=(",", ":")) and item[-1] is None)
            item[-2:] = ["SENT", at]
            continue
        if seq == 1:
            state, actions = old.start(cfg, stamp)
        else:
            before = state
            state, actions = old.step(cfg, before, events[kind](), stamp)
            require(kind != "Tick" or state != before or actions)
        expected = dict(phase=state.phase.value, round=state.round, missed=state.missed,
                        actions=[dict(type=type(a).__name__, **asdict(a)) for a in actions])
        require(text == json.dumps(expected, sort_keys=True, separators=(",", ":")))
        for a in actions:
            if isinstance(a, old.Notify):
                for item in messages.values():
                    if (item[0], item[2], item[3], item[-2]) == (a.channel, a.recipient, a.template, "PENDING"):
                        item[-2] = "CANCELLED"
                require(a.key not in messages)
                messages[a.key] = [a.channel, a.role, a.recipient, a.template, at, "PENDING", None]
            elif isinstance(a, old.RequestCheckpoint):
                require(a.key not in messages)
                messages[a.key] = ["checkpoint", "system", "sprite", a.reason, at, "PENDING", None]
            elif isinstance(a, old.CancelPending):
                for item in messages.values():
                    if item[3] in a.templates and item[-2] == "PENDING":
                        item[-2] = "CANCELLED"
            elif isinstance(a, old.IssueToken):
                tokens.append(["family", a.family_id, at, None])
            elif isinstance(a, old.RevokeTokens):
                for t in tokens:
                    if t[0] == "family" and t[-1] is None:
                        t[-1] = at
    require(state_text == _dump_state(state))
    actual = list(db.execute("SELECT token,role,recipient,issued_at,revoked_at FROM tokens "
                             "WHERE household_id=? ORDER BY rowid", (key,)))
    require([list(t[1:]) for t in actual] == tokens)
    require(all(re.fullmatch(r"[a-zA-Z0-9_-]{43}", t[0]) for t in actual))
    outbox = list(db.execute("SELECT * FROM outbox WHERE household_id=? ORDER BY position", (key,)))
    require([r[1] for r in outbox] == list(messages))
    for pos, name, _, channel, role, recipient, template, created, status, attempts, err, sent in outbox:
        require(pos > 0 and type(attempts) is int and attempts >= 0)
        require([channel, role, recipient, template, created, status, sent] == messages[name])
        if sent is not None:
            require(attempts > 0 and err is None)
        else:
            require((attempts == 0 and err is None) or
                    (attempts > 0 and type(err) is str and err.isidentifier()))
    return rows, outbox, state.round


def inspect_source(db, now):
    db.execute("PRAGMA trusted_schema=OFF")
    db.execute("PRAGMA query_only=ON")
    require(db.execute("PRAGMA user_version").fetchone() == (0,))
    require(db.execute("PRAGMA application_id").fetchone() == (0,))
    actual = db.execute("SELECT sql FROM sqlite_schema WHERE sql IS NOT NULL AND name NOT GLOB 'sqlite_*'")
    require(sorted(r[0] for r in actual) == _schema(DDL + ledger.SCHEMA + ledger.APPEND_ONLY_TRIGGERS))
    require(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)])
    require(db.execute("PRAGMA foreign_key_check").fetchall() == [])
    for table in ("ledger", "tokens", "outbox"):
        require(db.execute(f"SELECT household_id FROM {table} EXCEPT SELECT id FROM households").fetchone() is None)
    results = []
    for key, config, profile, state in db.execute("SELECT id, config, profile, state FROM households ORDER BY id"):
        require(type(key) is str and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", key))
        raw = _object(config, old.Config)
        ids = raw["family_ids"]
        require(type(ids) is list and ids and len(set(ids)) == len(ids))
        require(all(type(i) is str and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", i)
                    and i not in {"owner", "contact", "sprite", "system"} for i in ids))
        cfg = old.Config(household_id=key, family_ids=tuple(ids))
        require(_dump_config(cfg) == config)
        _validate_profile(profile, ids)
        rows, outbox, old_round = _history(db, cfg, state, now)
        results.append(SimpleNamespace(key=key, ids=tuple(ids), config=config, profile=profile,
                                       state=state, rows=rows, outbox=outbox, old_round=old_round))
    require(results)
    return results
