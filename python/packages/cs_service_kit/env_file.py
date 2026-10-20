from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

from dotenv import dotenv_values


def env_file_name(node_env: str | None) -> str:
    return ".env.production" if node_env == "production" else ".env"


def load_env_file(directory: str | Path, env: Mapping[str, str | None] | None = None) -> dict[str, str]:
    base_env = {k: v for k, v in (env if env is not None else os.environ).items() if v is not None}
    target = Path(directory) / env_file_name(base_env.get("NODE_ENV") or base_env.get("APP_ENV"))
    if not target.is_file():
        return base_env
    parsed = {k: v for k, v in dotenv_values(target).items() if v is not None}
    return {**parsed, **base_env}
