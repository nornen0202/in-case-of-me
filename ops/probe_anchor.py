"""V9, run on the Sprite: how fast the copy of the ledger's end is, and what it adds to a tick.

Uses the app's own client in another namespace, and a copy of the data folder, so the
household and its anchor are not touched. Prints times and counts only.
"""

import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

os.environ["ICM_GATEWAY_URL_TEMPLATE"] = "http://sprite.internal/v1/gateway/{provider}/{connection_id}/{path}"

from core.anchor import Anchor  # noqa: E402
from gateway import anchors  # noqa: E402

anchors.NAMESPACE = os.environ["ICM_PROBE"] = f"ledger-probe-{int(time.time())}"  # deleted at the end
ROUNDS = 10
TICK = (
    "import os, sys, time; from gateway import anchors; anchors.NAMESPACE = os.environ['ICM_PROBE']; from app import manage;"
    " sys.argv = ['manage', 'tick']; began = time.perf_counter(); code = manage.main();"
    " print('seconds', time.perf_counter() - began); sys.exit(code)"
)


def show(what, seconds):
    print(f"{what}: median {statistics.median(seconds):.3f} s, longest {max(seconds):.3f} s, {len(seconds)} times")


outside = anchors.PineconeAnchors.from_env()


def calls():
    household = "probe"
    assert outside.read(household) is None
    writes, reads, visible, older = [], [], [], 0
    for number in range(1, ROUNDS + 1):
        began = time.perf_counter()
        outside.write(household, Anchor(0, number, "0" * 64, "ACTIVE", "2027-01-01T00:00:00+00:00"))
        written = time.perf_counter()
        writes.append(written - began)
        seen = None
        while time.perf_counter() < written + 2:
            asked = time.perf_counter()
            found = outside.read(household)
            reads.append(time.perf_counter() - asked)
            new = found is not None and found.seq == number
            assert found is None or found.seq <= number
            if new and seen is None:
                seen = asked - written
            older += seen is not None and not new
            time.sleep(0.05)
        visible.append(float("inf") if seen is None else seen)
    show("write", writes)
    show("read", reads)
    show("until a read shows the written value", visible)
    print(f"older value after the new one was seen: {older} of {len(reads)} reads")


def ticks():
    with tempfile.TemporaryDirectory() as folder:
        data = Path(folder) / "icm-data"
        shutil.copytree("/home/sprite/icm-data", data)
        # Without the model connection, so the daily recheck does not run.
        env = {**os.environ, "ICM_DATA_DIR": str(data)}
        without = {k: v for k, v in env.items() if k != "ICM_CONNECTION_PINECONE"}
        inside, whole = {"with": [], "without": []}, {"with": [], "without": []}
        # One before counting: it writes the first anchor of the copy.
        for number in range(ROUNDS + 1):
            for name, settings in (("without", without), ("with", env)):
                began = time.perf_counter()
                done = subprocess.run([sys.executable, "-c", TICK], env=settings, capture_output=True, text=True, check=True)
                if number:
                    whole[name].append(time.perf_counter() - began)
                    inside[name].append(float(done.stdout.split()[-1]))
                if name == "with":
                    time.sleep(1)
        print(done.stdout.splitlines()[0])
        for name in inside:
            show(f"tick {name} the anchor, the command itself", inside[name])
            show(f"tick {name} the anchor, with starting Python", whole[name])


try:
    calls()
    ticks()
finally:
    outside._call("POST", "delete", json={"namespace": anchors.NAMESPACE, "deleteAll": True})
