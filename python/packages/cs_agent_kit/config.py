from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass

from cs_llm import LlmClient, LlmConfigError, create_llm_client, load_llm_limits


@dataclass(frozen=True)
class AgentEnv:
    port: int
    service_token: str
    llm: LlmClient | None = None
    metrics_token: str | None = None


class AgentConfigError(Exception):
    def __init__(self, problems: list[str]) -> None:
        super().__init__(f"Invalid agent configuration: {'; '.join(problems)}")
        self.problems = problems


def _blank_none(val: str | None) -> str | None:
    if val is None or val.strip() == "":
        return None
    return val.strip()


def load_agent_env(
    env: Mapping[str, str | None] | None = None,
    *,
    default_port: int,
    uses_llm: bool,
) -> AgentEnv:
    source = env if env is not None else os.environ
    problems: list[str] = []

    raw_port = _blank_none(source.get("PORT"))
    port = default_port
    if raw_port is not None:
        try:
            port = int(raw_port)
            if not (1 <= port <= 65535):
                problems.append("PORT must be between 1 and 65535")
        except ValueError:
            problems.append("PORT must be an integer")

    service_token = _blank_none(source.get("SERVICE_TOKEN"))
    if not service_token:
        problems.append("SERVICE_TOKEN is required")

    metrics_token = _blank_none(source.get("METRICS_TOKEN"))
    if metrics_token is not None and len(metrics_token) < 16:
        problems.append("METRICS_TOKEN must be at least 16 characters")

    llm: LlmClient | None = None
    if uses_llm:
        try:
            llm = create_llm_client(load_llm_limits(source))
        except LlmConfigError as exc:
            problems.extend(exc.problems)

    if problems or service_token is None:
        raise AgentConfigError(problems)

    return AgentEnv(
        port=port,
        service_token=service_token,
        llm=llm,
        metrics_token=metrics_token,
    )
