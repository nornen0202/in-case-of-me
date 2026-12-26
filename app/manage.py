"""Commands for the Sprite.

    python -m app.manage init household.json   enrol a household and print its links
    python -m app.manage tick                  what the scheduled wake-up runs
    python -m app.manage status                phase, waiting messages, ledger check
    python -m app.manage links                 print the owner's and the contact's links
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from app.settings import Settings
from core import ledger
from core.clock import SystemClock
from core.engine import Engine, Profile
from core.machine import Config, Tick
from core.outbox import Dispatcher, Sink
from core.store import IncompatibleDatabase, Store

RETRY_AFTER_SECONDS = (2, 10, 30)


def real_sinks() -> dict[str, Sink]:
    """Filled in once the platform checks show which connectors can send messages.

    Until then messages stay PENDING, and `tick` says so. Nothing is marked as sent
    that was not sent.
    """
    return {}


def init(engine: Engine, path: Path) -> None:
    raw = json.loads(path.read_text(encoding="utf-8"))
    config = Config(household_id=raw["household_id"], family_ids=tuple(raw["family"]))
    engine.enrol(config, Profile(raw["owner_name"], raw["contact_name"], raw["family"], raw.get("addresses", {})))


def tick(engine: Engine, sinks: dict[str, Sink], sleep=time.sleep) -> int:
    """Advance every household and deliver what is waiting. Returns how many messages remain."""
    dispatcher, remaining = Dispatcher(engine, sinks), 0
    for household_id in engine.household_ids():
        if engine.awaiting_owner(household_id):
            print(f"{household_id}: LOCKED_PENDING_OWNER")
            continue
        state, actions = engine.handle(household_id, Tick())
        report = dispatcher.run_once(household_id)
        for seconds in RETRY_AFTER_SECONDS if sinks else ():
            if not report.failed:
                break
            sleep(seconds)
            report = dispatcher.run_once(household_id)
        remaining += report.failed
        print(f"{household_id}: {state.phase.value}, {len(actions)} action(s), {report.failed} still waiting")
    return remaining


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
        phase = "LOCKED_PENDING_OWNER" if engine.awaiting_owner(household_id) else state.phase.value
        print(f"{household_id}: {phase}, missed {state.missed}, messages {counts}")
        print(f"  ledger {verdict}, {check.entries} rows, head {check.head[:16]}")
        all_ok &= check.ok
    return all_ok


def links(engine: Engine, base_url: str) -> None:
    for household_id in engine.household_ids():
        for role, letter in (("owner", "o"), ("contact", "c")):
            token = engine.active_token(household_id, role)
            if token:
                print(f"{household_id} {role}: {base_url}/{letter}/{token}")


def main() -> int:
    parser = argparse.ArgumentParser(description="In Case of Me")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init").add_argument("household", type=Path)
    for name in ("tick", "status", "links"):
        commands.add_parser(name)
    args = parser.parse_args()

    try:
        settings = Settings.from_env()
        engine = Engine(Store(settings.database), SystemClock())
    except IncompatibleDatabase as exc:
        print(str(exc), file=sys.stderr)
        return 2
    try:
        return _run(args, settings, engine)
    finally:
        engine.store.close()


def _run(args, settings, engine) -> int:
    if args.command == "init":
        if engine.store.converted:
            print("전환한 파일에 가구를 다시 등록할 수 없습니다.", file=sys.stderr)
            return 2
        init(engine, args.household)
        links(engine, settings.base_url)
    elif args.command == "tick":
        return 1 if tick(engine, real_sinks()) else 0
    elif args.command == "status":
        return 0 if status(engine) else 1
    else:
        links(engine, settings.base_url)
    return 0


if __name__ == "__main__":
    sys.exit(main())
