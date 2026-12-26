from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    data_dir: Path = Path("data")
    base_url: str = "http://127.0.0.1:8080"
    repository: str = ""  # shown on the proof page once there is a public one
    made_up: bool = False  # whether the household on the real clock is a fictional one, too

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> Settings:
        from core.compat import require

        directory = Path(env.get("ICM_DATA_DIR") or "")
        require(directory.is_absolute(), "ICM_DATA_DIR has to be an absolute path.")
        return cls(
            directory,
            (env.get("ICM_BASE_URL") or cls.base_url).rstrip("/"),
            env.get("ICM_REPOSITORY_URL") or "",
            env.get("ICM_MADE_UP") == "1",
        )

    @property
    def database(self) -> Path:
        return self.data_dir / "icm.sqlite"

    @property
    def demo_database(self) -> Path:
        return self.data_dir / "demo.sqlite"
