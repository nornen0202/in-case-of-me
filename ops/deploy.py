"""Copies the committed code to the Sprite, starts the web service and sets the hourly tick.

    python -m ops.deploy --org ORG [--public]

Only committed files that the service needs go over (`SERVED`), so local data, settings,
tests and the scorer's expected answers never do. The commit goes along in a file, and
/healthz repeats it.

Connection ids come from ICM_CONNECTION_PINECONE and ICM_CONNECTION_OPENROUTER on this
computer and are not printed. Both go to the tick. The web service gets only Pinecone, for
the end of the ledger (gateway/anchors.py): a visitor can never cause a model call.
Data on the Sprite lives in /home/sprite/icm-data, outside the code folder.
"""

from __future__ import annotations

import argparse
import os
import shlex
import subprocess
import tempfile
from collections.abc import Mapping
from pathlib import Path

ROOT = Path(__file__).parent.parent
SERVED = (
    "app", "binder", "core", "demo", "gateway",
    "ops/__init__.py", "ops/prepare_synthetic.py", "ops/household.example.json",
)
DATA = "/home/sprite/icm-data"
TICK = "hourly-tick"
GATEWAY = "http://sprite.internal/v1/gateway/{provider}/{connection_id}/{path}"
PINECONE, OPENROUTER = "ICM_CONNECTION_PINECONE", "ICM_CONNECTION_OPENROUTER"
SETUP = """
set -e
sudo rm -rf /home/sprite/icm.new && mkdir /home/sprite/icm.new
tar -xf /tmp/icm.tar -C /home/sprite/icm.new
[ -d /home/sprite/icm-venv ] || python3 -m venv /home/sprite/icm-venv
/home/sprite/icm-venv/bin/pip install -q fastapi uvicorn jinja2 httpx pypdf python-multipart
{prepare_data}
rm -rf /home/sprite/icm.old; [ ! -d /home/sprite/icm ] || mv /home/sprite/icm /home/sprite/icm.old
mv /home/sprite/icm.new /home/sprite/icm
"""

HEALTH = """
for i in 1 2 3 4 5 6 7 8 9 10; do
  curl -s http://127.0.0.1:8080/healthz | grep -q {commit} && echo "{commit} is running" && exit 0; sleep 1
done
echo "{commit} does not answer"; exit 1
"""


def setup_script(*, fresh_synthetic=False):
    # Explicitly requested for a brand new synthetic installation only.
    prepare = (
        "(cd /home/sprite/icm.new && ICM_DATA_DIR=/home/sprite/icm-data "
        "/home/sprite/icm-venv/bin/python -m ops.prepare_synthetic)"
        if fresh_synthetic else
        "test -f /home/sprite/icm-data/icm.sqlite && test -f /home/sprite/icm-data/demo.sqlite || exit 2"
    )
    return SETUP.format(prepare_data=prepare)


def check_connections(connections: Mapping[str, str], without_anchor: bool) -> None:
    """A forgotten variable must not switch the anchor off quietly."""
    if not connections.get(PINECONE) and not without_anchor:
        raise SystemExit(f"{PINECONE} is not set. Set it, or pass --without-anchor on purpose.")


def service_environment(base_url: str, connections: Mapping[str, str]) -> dict[str, str]:
    environment = {"ICM_DATA_DIR": DATA, "ICM_BASE_URL": base_url}
    if connections.get(PINECONE):
        environment |= {"ICM_GATEWAY_URL_TEMPLATE": GATEWAY, PINECONE: connections[PINECONE]}
    # For the pages: "1" if the household is fictional, and the address of a public repository.
    environment |= {name: connections.get(name, "") for name in ("ICM_MADE_UP", "ICM_REPOSITORY_URL")}
    return {name: value for name, value in environment.items() if value}


def tick_command(connections: Mapping[str, str]) -> str:
    """A schedule has no setting for the environment, so it is part of the command."""
    environment = service_environment("", connections)
    if connections.get(OPENROUTER):
        environment |= {"ICM_GATEWAY_URL_TEMPLATE": GATEWAY, OPENROUTER: connections[OPENROUTER]}
    settings = " ".join(f"{name}={shlex.quote(value)}" for name, value in environment.items())
    return f"cd /home/sprite/icm && {settings} /home/sprite/icm-venv/bin/python -m app.manage tick"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--org", required=True)
    parser.add_argument("--sprite", default="icm-main")
    parser.add_argument("--fly", default="fly")
    parser.add_argument("--base-url", default="", help="public address, for links in messages")
    parser.add_argument("--public", action="store_true", help="open the address to everyone")
    parser.add_argument("--fresh-synthetic", action="store_true",
                        help="prepare an isolated synthetic installation once")
    parser.add_argument("--without-anchor", action="store_true",
                        help="deploy without the Pinecone connection; a household that had an anchor then stands still")
    args = parser.parse_args()
    check_connections(os.environ, args.without_anchor)
    # Windows does not start a program from a relative path with forward slashes.
    args.fly = str(Path(args.fly).resolve()) if Path(args.fly).exists() else args.fly

    def fly(*rest: str, quiet: bool = False) -> None:
        head, tail = (rest[: rest.index("--")], rest[rest.index("--") :]) if "--" in rest else (rest, ())
        hidden = subprocess.DEVNULL if quiet else None
        done = subprocess.run([args.fly, "sprites", *head, "-o", args.org, *tail],
                              stdin=subprocess.DEVNULL, stdout=hidden, stderr=hidden)
        if done.returncode:
            # Without the arguments: they can hold a connection id.
            raise SystemExit(f"fly sprites {' '.join(rest[:2])} failed with code {done.returncode}.")

    # Refuse to put code on a Sprite that could spend without a limit.
    limit = subprocess.run(
        [args.fly, "sprites", "spend-limit", args.sprite, "--json", "-o", args.org],
        capture_output=True, text=True, check=True, stdin=subprocess.DEVNULL,
    ).stdout
    if '"amount_cents"' not in limit:
        raise SystemExit("No spend limit is set on this Sprite. Set one first.")

    cache = ROOT / ".cache"
    cache.mkdir(mode=0o700, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache) as folder:
        archive = Path(folder) / "icm.tar"
        commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, check=True, capture_output=True, text=True).stdout
        subprocess.run(["git", "archive", "--format=tar", "-o", str(archive), f"--add-virtual-file=COMMIT:{commit.strip()}",
                        "HEAD", *SERVED], cwd=ROOT, check=True)
        fly("file", "push", "-s", args.sprite, str(archive), "/tmp/icm.tar")
    fly("exec", "-s", args.sprite, "--", "sh", "-lc", setup_script(fresh_synthetic=args.fresh_synthetic))
    environment = service_environment(args.base_url, os.environ)
    fly(
        "services", "register", args.sprite, "http", "--port", "8080", "--cwd", "/home/sprite/icm",
        "--restart", "always", *(x for k, v in environment.items() for x in ("--env", f"{k}={v}")),
        "--", "/home/sprite/icm-venv/bin/uvicorn", "app.main:create_app", "--factory",
        "--host", "0.0.0.0", "--port", "8080", "--no-access-log",
        quiet=True,  # the reply repeats the connection ids, here and below
    )
    # Registering the same settings again leaves the old process running.
    fly("services", "restart", args.sprite, "http", quiet=True)
    known = subprocess.run([args.fly, "sprites", "automations", "get", args.sprite, TICK, "-o", args.org],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    # Three minutes: retries of messages can take 42 seconds and the daily recheck 60.
    fly("automations", "create" if known.returncode else "update", args.sprite, TICK, "--cron", "0 * * * *",
        "--exec", "--after", "sleep_if_woken", "--timeout", "3m", "--", "sh", "-c", tick_command(os.environ), quiet=True)
    print("Connections:", ", ".join(n for n in (PINECONE, OPENROUTER) if os.environ.get(n)) or "none")
    if args.public:
        fly("config", "update", args.sprite, "--url-auth", "public")
    fly("url", args.sprite)
    fly("exec", "-s", args.sprite, "--", "sh", "-c", HEALTH.format(commit=commit.strip()[:7]))


if __name__ == "__main__":
    main()
