from __future__ import annotations

import os
import sys
from pathlib import Path

import uvicorn

ROOT_DIR = Path(__file__).resolve().parents[3]
PACKAGES_DIR = ROOT_DIR / "python" / "packages"
if str(PACKAGES_DIR) not in sys.path:
    sys.path.insert(0, str(PACKAGES_DIR))

from cs_agent_kit import create_agent_app, load_agent_env  # noqa: E402
from cs_service_kit import Logger, load_env_file  # noqa: E402

from .agent import documentation_agent  # noqa: E402


def build_app():
    service_dir = Path(__file__).resolve().parents[1]
    env = load_env_file(service_dir)
    cfg = load_agent_env(env, default_port=8085, uses_llm=True)
    return create_agent_app(
        agent=documentation_agent,
        service_token=cfg.service_token,
        logger=Logger(),
        llm=cfg.llm,
        metrics_token=cfg.metrics_token,
    ), cfg.port


if __name__ == "__main__":
    app, port = build_app()
    uvicorn.run(app, host="0.0.0.0", port=port)
else:
    if os.environ.get("SERVICE_TOKEN"):
        app, _ = build_app()
