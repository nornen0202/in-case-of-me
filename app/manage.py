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
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.record import RECHECKS, RecordFile
from app.settings import Settings
from app.sleep import read_clocks
from binder.desk import Desk
from binder.documents import split
from binder.recheck import CALL_SECONDS, in_words, not_checked, recheck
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
# The daily recheck. Not at midnight, when the free model's daily count may just be changing.
ASK_FROM_HOUR_UTC = 1
ASK_ONCE_MORE_AFTER = timedelta(hours=6)
DEMO = Path(__file__).parent.parent / "demo"


def init(engine: Engine, path: Path) -> None:
    raw = json.loads(path.read_text(encoding="utf-8"))
    config = Config(household_id=raw["household_id"], family_ids=tuple(raw["family"]))
    engine.enrol(config, Profile(raw["owner_name"], raw["contact_name"], raw["family"], raw.get("addresses", {})))


def tick(engine: Engine, sinks: dict[str, Sink], sleep=time.sleep, record: RecordFile | None = None) -> int:
    """Advance every household and deliver what is waiting. Returns how many messages remain."""
    dispatcher, remaining = Dispatcher(engine, sinks), 0
    for household_id in engine.household_ids():
        rows_before = _rows(engine, household_id)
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
        outside = engine.catch_up(household_id)
        held = "".join(f", held: {a.reason}" for a in actions if isinstance(a, Held))
        print(f"{household_id}: {state.phase.value}, {len(actions)} action(s), {report.failed} still waiting,"
              f" anchor {outside}{held}")
        if record:
            rows = _rows(engine, household_id)
            run = {"at": state.last_tick_at.isoformat(), "ledger_row": rows, "anchor": outside}
            record.update(run=run | {"clocks": read_clocks()})
            record.add_wake_up(run | {"new_rows": rows - rows_before, "held": bool(held)})
    return remaining


def _rows(engine: Engine, household_id: str) -> int:
    with engine.store.reading() as db:
        return db.execute("SELECT max(seq) FROM ledger WHERE household_id = ?", (household_id,)).fetchone()[0]


def ask_again(folder: Path, record: RecordFile, clock) -> None:
    """Asks the page's questions again (`binder/recheck.py`): six a day, and once more what failed.

    The first tick after 01:00 UTC asks all of them. The first tick at least six hours after
    that asks those that could not be checked. Then nothing more until the next day.
    """
    gateway = GatewaySettings.from_env()
    if not (gateway.url_template and {"pinecone", "openrouter"} <= set(gateway.connections)):
        return
    now, last = clock.now(), record.read().recheck
    chunks = [c for d in LocalFolder(DEMO / "binder").documents() for c in split(d)]
    desk = Desk(DEMO / "answers.json", chunks)
    if last.get("date") != f"{now:%Y-%m-%d}":
        if now.hour < ASK_FROM_HOUR_UTC:
            return
        last = {"date": f"{now:%Y-%m-%d}", "at": now.isoformat(), "answers": {}}
        ids = list(desk.questions)
    else:
        began = datetime.fromisoformat(last["at"]) if "at" in last else (
            datetime.fromisoformat(last["date"]).replace(tzinfo=timezone.utc))
        ids = not_checked(desk.questions, last["answers"])
        if last.get("again") or not ids or now < began + ASK_ONCE_MORE_AFTER:
            return
        last = last | {"again": now.isoformat()}
    # Written first: if this dies on the way, the same questions are not asked at every tick.
    record.update(recheck=last)
    answers = recheck(desk, chunks, HttpGateway(gateway, timeout=CALL_SECONDS), clock.now, ids)
    record.update(recheck=last | {"answers": last["answers"] | answers})
    with (folder / RECHECKS).open("a", encoding="utf-8") as history:
        history.write(json.dumps({"date": last["date"], "answers": answers}) + "\n")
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
