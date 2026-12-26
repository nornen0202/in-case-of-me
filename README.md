# In Case of Me

A personal agent that sleeps on a Fly.io Sprite and wakes once a week to ask if I'm still here. If I stop answering and the person I trust confirms it, it wakes up for my family and answers their questions from the binder I keep in Box, quoting the exact document.

Built during Fly.io Hack-mas 2026 (December 26, 2026 to January 1, 2027). Work in progress.

- How it works and why: [docs/DESIGN.md](docs/DESIGN.md)
- Measurement protocol: [docs/PROTOCOL.md](docs/PROTOCOL.md)
- What we checked on the platform: [docs/platform-verification.md](docs/platform-verification.md)

## Run it locally

Needs Python 3.11 or later.

```sh
python -m venv .venv
.venv/bin/pip install -e '.[dev]'        # Windows: .venv\Scripts\pip
.venv/bin/python -m uvicorn app.main:create_app --factory --port 8080 --no-access-log
```

Open http://127.0.0.1:8080/demo and press "Skip 3 weeks".

```sh
.venv/bin/python -m pytest -q
.venv/bin/python -m eval.simulate --schedules 1000 --seed 20261226
```
