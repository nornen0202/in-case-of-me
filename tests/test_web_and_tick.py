"""The web server and the scheduled tick as real processes that share one data folder."""

import os
import re
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import httpx
import pytest

from core import ledger
from core.clock import SystemClock
from core.engine import Engine
from core.store import Store

ROOT = Path(__file__).parent.parent
TICKS = """
import sys, threading, time
from app import manage
from app.settings import Settings
from core.clock import SystemClock
from core.engine import Engine
from core.outbox import Inbox
from core.store import Store

engine = Engine(Store(Settings.from_env().database), SystemClock())
stop = threading.Event()
threading.Thread(target=lambda: (sys.stdin.read(), stop.set()), daemon=True).start()
print("ready", flush=True)
while not stop.is_set():
    assert manage.tick(engine, {"inbox": Inbox(engine)}) == 0
    print(time.time(), flush=True)
    # SQLite's lock is not fair: a loop without any pause kept requests waiting for seconds.
    time.sleep(0.01)
"""


class Installation:
    def __init__(self, folder):
        self.data = folder / "icm-data"
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.url = f"http://127.0.0.1:{s.getsockname()[1]}"
        self.env = {**os.environ, "ICM_DATA_DIR": str(self.data), "ICM_BASE_URL": self.url,
                    "PYTHONPATH": str(ROOT), "PYTHONIOENCODING": "utf-8"}
        self.web = None

    def run(self, *args):
        return subprocess.run([sys.executable, *args], cwd=ROOT, env=self.env, timeout=60, capture_output=True, text=True)

    def start(self):
        port = self.url.rsplit(":", 1)[1]
        self.web = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:create_app", "--factory", "--port", port, "--no-access-log"],
            cwd=ROOT, env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        for _ in range(150):
            try:
                return httpx.get(self.url + "/healthz")
            except httpx.TransportError:
                assert self.web.poll() is None, "the web server stopped"
                time.sleep(0.1)
        raise AssertionError("the web server did not start")

    def kill(self):
        if self.web and self.web.poll() is None:
            self.web.kill()
            self.web.wait(10)


@pytest.fixture
def installation(tmp_path):
    here = Installation(tmp_path.resolve())
    yield here
    here.kill()


def test_first_start_kill_and_restart(installation):
    here = installation
    assert here.run("-m", "ops.prepare_synthetic").returncode == 0
    assert here.start().json() == {"ok": True, "commit": None}
    first = here.run("-m", "app.manage", "tick")
    assert first.returncode == 0 and "winters: ACTIVE" in first.stdout and "0 still waiting" in first.stdout
    here.kill()
    assert here.start().status_code == 200
    assert httpx.get(here.url + "/demo").status_code == 200
    assert here.run("-m", "app.manage", "tick").returncode == 0
    status = here.run("-m", "app.manage", "status")
    assert status.returncode == 0 and "ledger ok" in status.stdout


def test_requests_and_ticks_write_at_the_same_time(installation):
    here = installation
    assert here.run("-m", "ops.prepare_synthetic").returncode == 0
    here.start()
    with closing(Store(here.data / "icm.sqlite")) as store:
        owner = f"{here.url}/o/{Engine(store, SystemClock()).active_token('winters', 'owner')}"
    client = httpx.Client()  # slow to make, so before the ticks start
    ticks = subprocess.Popen([sys.executable, "-c", TICKS], cwd=ROOT, env=here.env, text=True,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    lines = iter(ticks.stdout.readline, "")
    assert next(lines).strip() == "ready"

    enough = time.monotonic() + 3

    def press(_):
        form = re.search(r'name="request_id" value="([^"]+)"', client.get(owner).text).group(1)
        reply = client.post(owner, data={"request_id": form})
        return reply.status_code, time.time()

    presses = []
    with client, ThreadPoolExecutor(2) as pool:
        while time.monotonic() < enough:
            presses += pool.map(press, range(4))
    output, errors = ticks.communicate(timeout=60)
    assert ticks.returncode == 0, errors
    assert {code for code, _ in presses} == {303}
    ticked = [float(line) for line in output.splitlines() if re.fullmatch(r"[\d.]+", line)]
    pressed = sorted(at for _, at in presses)
    assert len(presses) >= 8
    # Both sides kept writing during the same seconds, or this test shows nothing.
    assert sum(pressed[0] < at < pressed[-1] for at in ticked) >= 5
    here.kill()
    with closing(Store(here.data / "icm.sqlite")) as store, store.reading() as db:
        assert ledger.verify(db, "winters").ok
        kinds = [entry.kind for entry in ledger.entries(db, "winters")]
        assert kinds.count("OwnerCheckIn") == len(presses)
        assert db.execute("SELECT count(*) FROM outbox WHERE status = 'PENDING'").fetchone() == (0,)
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
