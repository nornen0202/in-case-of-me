"""Commands for the Sprite.

    python -m app.manage init household.json   enrol a household and print its links
    python -m app.manage tick                  what the scheduled wake-up runs
    python -m app.manage status                phase, waiting messages, ledger check
    python -m app.manage links                 print everyone's links
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from app.record import RecordFile
from app.settings import Settings
from binder.desk import Desk
from binder.documents import split
from binder.recheck import CALL_SECONDS, in_words, recheck
from binder.sources import LocalFolder
from core import ledger
from core.clock import SystemClock
from core.engine import Engine, Profile
from core.machine import Config, Held, Tick
from core.outbox import Dispatcher, Inbox, Sink
from core.store import IncompatibleDatabase, Store
from demo.sessions import DemoSessions
from gateway.anchors import PineconeAnchors
from gateway.client import GatewaySettings, HttpGateway

RETRY_AFTER_SECONDS = (2, 10, 30)
DEMO = Path(__file__).parent.parent / "demo"


def init(engine: Engine, path: Path) -> None:
    raw = json.loads(path.read_text(encoding="utf-8"))
    config = Config(household_id=raw["household_id"], family_ids=tuple(raw["family"]))
    engine.enrol(config, Profile(raw["owner_name"], raw["contact_name"], raw["family"], raw.get("addresses", {})))


def tick(engine: Engine, sinks: dict[str, Sink], sleep=time.sleep, record: RecordFile | None = None) -> int:
    """Advance every household and deliver what is waiting. Returns how many messages remain."""
    dispatcher, remaining = Dispatcher(engine, sinks), 0
    for household_id in engine.household_ids():
        if engine.anchors:
            engine.anchors.wake_up(household_id)  # before the database is locked
        state, actions = engine.handle(household_id, Tick())
        report = dispatcher.run_once(household_id)
        for seconds in RETRY_AFTER_SECONDS if sinks else ():
            if not report.failed:
                break
            sleep(seconds)
            report = dispatcher.run_once(household_id)
        remaining += report.failed
        outside = engine.catch_up(household_id) if engine.anchors else "not used"
        held = "".join(f", held: {a.reason}" for a in actions if isinstance(a, Held))
        print(f"{household_id}: {state.phase.value}, {len(actions)} action(s), {report.failed} still waiting,"
              f" anchor {outside}{held}")
        if record:
            with engine.store.reading() as db:
                row = db.execute("SELECT max(seq) FROM ledger WHERE household_id = ?", (household_id,)).fetchone()[0]
            record.update(run={"at": state.last_tick_at.isoformat(), "ledger_row": row, "anchor": outside})
    return remaining


def ask_again(folder: Path, record: RecordFile, clock) -> None:
    """The first tick of a day (UTC) asks the page's questions again (`binder/recheck.py`)."""
    gateway = GatewaySettings.from_env()
    today = f"{clock.now():%Y-%m-%d}"
    if not (gateway.url_template and {"pinecone", "openrouter"} <= set(gateway.connections)):
        return
    if record.read().recheck.get("date") == today:
        return
    # Written first: if this dies on the way, it is not tried again before tomorrow.
    record.update(recheck={"date": today, "answers": {}})
    chunks = [c for d in LocalFolder(DEMO / "binder").documents() for c in split(d)]
    desk = Desk(DEMO / "answers.json", chunks)
    answers = recheck(desk, chunks, HttpGateway(gateway, timeout=CALL_SECONDS), clock.now)
    record.update(recheck={"date": today, "answers": answers})
    with (folder / "rechecks.jsonl").open("a", encoding="utf-8") as history:
        history.write(json.dumps({"date": today, "answers": answers}) + "\n")
    print(f"asked again: {in_words(answers)}")


def status(engine: Engine) -> bool:
    all_ok = True
    for household_id in engine.household_ids():
        _, state = engine.load(household_id)
        with engine.store.reading() as db:
            check = ledger.verify(db, household_id)
            counts = dict(
                db.execute(
                    "SELECT status, count(*) FROM outbox WHERE household_id = ? GROUP BY status", (household_id,)
                )
            )
        verdict = "ok" if check.ok else f"BROKEN at row {check.broken_at}"
        print(f"{household_id}: {state.phase.value}, missed {state.missed}, messages {counts}")
        print(f"  ledger {verdict}, {check.entries} rows, head {check.head[:16]}")
        all_ok &= check.ok
    return all_ok


def links(engine: Engine, base_url: str) -> None:
    for household_id in engine.household_ids():
        config, _ = engine.load(household_id)
        people = [("owner", "owner", "o"), ("contact", "contact", "c")]
        for recipient, role, letter in people + [(f, "member", "i") for f in config.family_ids]:
            token = engine.active_token(household_id, recipient, role)
            if token:
                print(f"{household_id} {recipient}: {base_url}/{letter}/{token}")


def main() -> int:
    parser = argparse.ArgumentParser(description="In Case of Me")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init").add_argument("household", type=Path)
    for name in ("tick", "status", "links"):
        commands.add_parser(name)
    args = parser.parse_args()

    try:
        settings = Settings.from_env()
        engine = Engine(Store(settings.database), SystemClock(), PineconeAnchors.from_env())
    except IncompatibleDatabase as exc:
        print(str(exc), file=sys.stderr)
        return 2
    try:
        return _run(args, settings, engine)
    finally:
        engine.store.close()


def _run(args, settings, engine) -> int:
    if args.command == "init":
        init(engine, args.household)
        links(engine, settings.base_url)
    elif args.command == "tick":
        record = RecordFile(settings.data_dir)
        waiting = tick(engine, {"inbox": Inbox(engine)}, record=record)
        # After the household: trouble with the try-it page must not stop a check-in.
        demo = DemoSessions(settings.demo_database)
        try:
            demo.forget_old_sessions()
        finally:
            demo.store.close()
        # Last, because it is slow and nothing depends on it.
        ask_again(settings.data_dir, record, engine.clock)
        return 1 if waiting else 0
    elif args.command == "status":
        return 0 if status(engine) else 1
    else:
        links(engine, settings.base_url)
    return 0


if __name__ == "__main__":
    sys.exit(main())
