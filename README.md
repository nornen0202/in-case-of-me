# In Case of Me

A personal agent that sleeps on a Fly.io Sprite. It wakes for a few seconds every hour to check, and asks me once a week if I'm still here. If I stop answering and the person I trust confirms it, it opens my family binder to my family. The try-it page also shows questions to a made-up binder, each answered with a quote from the exact document or with "I could not find that in the binder."

A Sprite can be restored to an earlier checkpoint, and that must not undo my "I'm still here". So the end of the ledger is also kept outside, in Pinecone. When the two do not match, everything starts again from zero, and the family's link shows nothing unless they do. In 1,000 simulated half-years with 2,741 restores, this version opened or showed the binder against the rules 0 times, plus 1 case of a known limit. The version before showed it 1,758 times. ([Result](docs/PROTOCOL.md#2026-12-27-result-of-m1b), [known limits](docs/DESIGN.md#known-limits).)

Fly.io connectors in use: Pinecone, for that record and for search, and OpenRouter, for a free model that asks the six questions of the try-it page again once a day. Both are called by the agent's own scheduled runs, and Pinecone also when the owner, contact or family of the real household use their links. A visitor's click calls neither. Deepgram was only tried, and Box is not connected. Asking in your own words was measured, but is not in the public service.

Built during Fly.io Hack-mas 2026 (December 26, 2026 to January 1, 2027). Work in progress.

- `/demo` is the try-it page with a made-up family, and `/proof` shows what the agent wrote down about itself.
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
.venv/bin/python -m eval.simulate --schedules 1000 --seed 20261226 --restores with-anchor   # or without-anchor
```

## Deploy to a Sprite

```sh
export ICM_CONNECTION_PINECONE=... ICM_CONNECTION_OPENROUTER=...    # ids of the connections
export ICM_MADE_UP=1                                                 # only if the household is a fictional one
python -m ops.deploy --org ORG --fresh-synthetic    # once, for a new installation
python -m ops.deploy --org ORG                      # later versions; the data stays
```

This also sets the hourly schedule. It stops if the Pinecone connection is not set, because without it there is no anchor. `--without-anchor` goes on anyway. Without the OpenRouter connection there is no daily recheck. Only committed files that the service needs are copied. The Sprite must have a spend limit first. `--public` opens its address to everyone.
