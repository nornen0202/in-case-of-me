"""Copies the committed code to the Sprite and starts the web service.

    python -m ops.deploy --org ORG [--public]

Only what is committed goes over (`git archive`), so local data and settings never do.
Data on the Sprite lives in /home/sprite/icm-data, outside the code folder.
"""

from __future__ import annotations

import argparse
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).parent.parent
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


def setup_script(*, fresh_synthetic=False):
    # Explicitly requested for a brand new synthetic installation only.
    prepare = (
        "(cd /home/sprite/icm.new && ICM_DATA_DIR=/home/sprite/icm-data "
        "/home/sprite/icm-venv/bin/python -m ops.prepare_synthetic)"
        if fresh_synthetic else
        "test -f /home/sprite/icm-data/icm.sqlite && test -f /home/sprite/icm-data/demo.sqlite || exit 2"
    )
    return SETUP.format(prepare_data=prepare)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--org", required=True)
    parser.add_argument("--sprite", default="icm-main")
    parser.add_argument("--fly", default="fly")
    parser.add_argument("--base-url", default="", help="public address, for links in messages")
    parser.add_argument("--public", action="store_true", help="open the address to everyone")
    parser.add_argument("--fresh-synthetic", action="store_true",
                        help="prepare an isolated synthetic installation once")
    args = parser.parse_args()

    def fly(*rest: str) -> None:
        head, tail = (rest[: rest.index("--")], rest[rest.index("--") :]) if "--" in rest else (rest, ())
        subprocess.run([args.fly, "sprites", *head, "-o", args.org, *tail], check=True, stdin=subprocess.DEVNULL)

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
        subprocess.run(["git", "archive", "--format=tar", "-o", str(archive), "HEAD"], cwd=ROOT, check=True)
        fly("file", "push", "-s", args.sprite, str(archive), "/tmp/icm.tar")
    fly("exec", "-s", args.sprite, "--", "sh", "-lc", setup_script(fresh_synthetic=args.fresh_synthetic))
    fly(
        "services", "register", args.sprite, "http", "--port", "8080", "--cwd", "/home/sprite/icm",
        "--env", "ICM_DATA_DIR=/home/sprite/icm-data", "--env", f"ICM_BASE_URL={args.base_url}",
        "--", "/home/sprite/icm-venv/bin/uvicorn", "app.main:create_app", "--factory",
        "--host", "0.0.0.0", "--port", "8080", "--no-access-log",
    )
    if args.public:
        fly("config", "update", args.sprite, "--url-auth", "public")
    fly("url", args.sprite)


if __name__ == "__main__":
    main()
