# In Case of Me

A personal agent that sleeps on a Fly.io Sprite. It wakes for a few seconds every hour to check, and asks me once a week if I'm still here. If I stop answering and the person I trust confirms it, it opens my family binder to my family. The try-it page also shows questions to a made-up binder, each answered with a quote from the exact document or with "I could not find that in the binder."

Restoring an old checkpoint does not open it: when time looks wrong, everything starts again from zero. The exceptions are listed under "Known limits" in the design.

Built during Fly.io Hack-mas 2026 (December 26, 2026 to January 1, 2027). Work in progress.

- How it works and why: [docs/DESIGN.md](docs/DESIGN.md)
- Measurement protocol and results: [docs/PROTOCOL.md](docs/PROTOCOL.md)
- What we checked on the platform: [docs/platform-verification.md](docs/platform-verification.md)

## Run it locally

Needs Python 3.11 or later.

```sh
python -m venv .venv
.venv/bin/pip install -e '.[dev]'        # Windows: .venv\Scripts\pip
```

Prepare a new data folder with a made-up household, then start the web app. The folder has to be named `icm-data` and must not exist yet or be empty.

```sh
export ICM_DATA_DIR=/tmp/try-icm/icm-data    # an absolute path
mkdir -p /tmp/try-icm
.venv/bin/python -m ops.prepare_synthetic
.venv/bin/uvicorn app.main:create_app --factory --port 8080 --no-access-log
```

Open http://127.0.0.1:8080/demo and press "Skip 3 weeks".

In a second terminal, with the same `ICM_DATA_DIR`:

```sh
.venv/bin/python -m app.manage tick      # what the hourly wake-up runs
.venv/bin/python -m app.manage status    # phase, waiting messages, ledger check
.venv/bin/python -m app.manage links     # the private links: treat the output like passwords
```

A database in another storage format is refused and left as it is.

## Tests

```sh
.venv/bin/python -m pytest -q
.venv/bin/python -m eval.simulate --schedules 1000 --seed 20261226
```

## Deploy to a Sprite

```sh
python -m ops.deploy --org ORG --fresh-synthetic    # once, for a new installation
python -m ops.deploy --org ORG                      # later versions; the data stays
```

Only committed files that the service needs are copied. The Sprite must have a spend limit first. `--public` opens its address to everyone.
