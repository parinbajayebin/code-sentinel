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

from .agent import StyleAgent  # noqa: E402
from .sandbox import DEFAULT_SANDBOX_IMAGE, DockerSandbox, ProcessSandbox, Sandbox  # noqa: E402


def _create_sandbox(env: dict[str, str]) -> Sandbox:
    mode = env.get("SANDBOX_MODE", "").strip() or "docker"
    if mode == "process":
        return ProcessSandbox(root=env.get("LINT_ROOT", "").strip() or "/opt/lint")
    if mode != "docker":
        raise ValueError(f'SANDBOX_MODE must be "docker" or "process", got "{mode}"')
    return DockerSandbox(image=env.get("STYLE_SANDBOX_IMAGE", "").strip() or DEFAULT_SANDBOX_IMAGE)


def build_app():
    service_dir = Path(__file__).resolve().parents[1]
    env = load_env_file(service_dir)
    cfg = load_agent_env(env, default_port=8082, uses_llm=False)
    agent = StyleAgent(_create_sandbox(env))
    return create_agent_app(
        agent=agent,
        service_token=cfg.service_token,
        logger=Logger(),
        metrics_token=cfg.metrics_token,
        health_check=agent.health,
    ), cfg.port


if __name__ == "__main__":
    app, port = build_app()
    uvicorn.run(app, host="0.0.0.0", port=port)
else:
    if os.environ.get("SERVICE_TOKEN"):
        app, _ = build_app()
