# In Case of Me

A personal agent that sleeps on a Fly.io Sprite and wakes once a week to ask if I'm still here. If I stop answering and the person I trust confirms it, it wakes up for my family and answers their questions from the binder I keep in Box, quoting the exact document.

Built during Fly.io Hack-mas 2026 (December 26, 2026 to January 1, 2027). Work in progress.

- How it works and why: [docs/DESIGN.md](docs/DESIGN.md)
- Measurement protocol: [docs/PROTOCOL.md](docs/PROTOCOL.md)
- What we checked on the platform: [docs/platform-verification.md](docs/platform-verification.md)

## 구형 가계 파일 전환

367a710의 정지·격리된 사본에는 [오프라인 전환과 복구 절차](docs/OFFLINE.md)를 적용한다.
일반 실행에서는 웹과 CLI·예약이 같은 절대 경로 `ICM_DATA_DIR`을 명시해야 한다.
기존 서버 중지·과거 링크 차단·출처 확인이 되지 않으면 전환하지 않는다.

## Run it locally

Needs Python 3.11 or later.

```sh
python -m venv .venv
.venv/bin/pip install -e '.[dev]'        # Windows: .venv\Scripts\pip
```

로컬 합성 시연은 위 가상 환경에서 아래 Python 예제로 실행한다. 이번 실행만을 위한
빈 임시 폴더를 따로 만든다. 기존 서비스의 데이터 경로를 바꾸거나 복구하는 절차로
사용하지 않는다.

```python
import os
from pathlib import Path
from tempfile import mkdtemp
import uvicorn
from app.main import create_app
from ops.prepare_synthetic import prepare

os.environ["ICM_DATA_DIR"] = str(Path(mkdtemp(prefix="icm-synthetic-")).resolve() / "icm-data")
prepare()
uvicorn.run(create_app(), host="127.0.0.1", port=8080, access_log=False)
```

Open http://127.0.0.1:8080/demo and press "Skip 3 weeks".

일반 웹 시작과 CLI는 기존 DB만 연다. `init`도 확인된 DB 안에 가구를 등록한다.
구형·누락·불완전한 파일과 미정리 SQLite 부속 파일이 있으면 가동을 중단한다.
웹은 가계와 데모 둘 다 통과해야 시작하며 CLI는 가계 DB 검사에 실패하면 코드 2로 끝난다.
기존 파일을 덮거나 부속 파일을 지우지 않는다. 가동 거부는 기존 링크의 철회를
기록하지 않는다. 구버전이나 공개 당시의 사본을 열면 그 링크가 여전히 유효할 수 있다.

```sh
.venv/bin/python -m pytest -q
.venv/bin/python -m eval.simulate --schedules 1000 --seed 20261226
```

## First start for an isolated synthetic service

Only for a verified new synthetic installation, select `--fresh-synthetic` once.
The preparation code must be in the same commit as the service. Existing app
directories and nonempty data directories are refused. An interrupted first start
remains blocked. Keep the directory intact for inspection. Do not use this option to
recover a missing database. Normal starts require both files.

Run management commands and scheduled ticks from the same application directory
with the same absolute data directory as the web service. For example:

```sh
ICM_DATA_DIR=/home/sprite/icm-data /home/sprite/icm-venv/bin/python -m app.manage status
ICM_DATA_DIR=/home/sprite/icm-data /home/sprite/icm-venv/bin/python -m app.manage tick
```

These commands do not install a schedule. Without a delivery adapter a pending
message remains pending and tick returns 1.
