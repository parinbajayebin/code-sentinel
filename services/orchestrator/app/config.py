from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass

from cs_contracts import ALL_AGENTS, AgentKind

DEFAULT_GROQ_ACCOUNT = "default"
DEFAULT_AGENT_TIMEOUT_MS = 20_000
DEFAULT_CONFIDENCE_THRESHOLD = 0.8

_URL_ENV: dict[AgentKind, str] = {
    AgentKind.SECURITY: "AGENT_SECURITY_URL",
    AgentKind.STYLE: "AGENT_STYLE_URL",
    AgentKind.PERFORMANCE: "AGENT_PERFORMANCE_URL",
    AgentKind.LOGIC: "AGENT_LOGIC_URL",
    AgentKind.DOCUMENTATION: "AGENT_DOCUMENTATION_URL",
}
_ACCOUNT_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
_PG_URL_RE = re.compile(r"^postgres(?:ql)?://\S+$")


@dataclass(frozen=True)
class ContextConfig:
    max_findings: int = 20
    timeout_ms: int = 5000
    min_similarity: float = 0.8


@dataclass(frozen=True)
class OrchestratorConfig:
    port: int
    service_token: str
    job_retention_ms: int
    llm_agent_timeout_ms: int
    agent_wake_ms: int
    agent_timeout_ms: int
    agent_urls: dict[AgentKind, str]
    groq_accounts: dict[AgentKind, str]
    context: ContextConfig
    database_url: str | None = None
    metrics_token: str | None = None


class OrchestratorConfigError(Exception):
    def __init__(self, problems: list[str]) -> None:
        super().__init__(f"Invalid orchestrator configuration: {'; '.join(problems)}")
        self.problems = problems


def _blank_none(val: str | None) -> str | None:
    if val is None or val.strip() == "":
        return None
    return val.strip()


def _parse_int(
    env: Mapping[str, str | None],
    key: str,
    low: int,
    high: int,
    default: int,
    problems: list[str],
) -> int:
    raw = _blank_none(env.get(key))
    if raw is None:
        return default
    try:
        val = int(raw)
    except ValueError:
        problems.append(f"{key} must be an integer")
        return default
    if not (low <= val <= high):
        problems.append(f"{key} must be between {low} and {high}")
        return default
    return val


def load_orchestrator_config(env: Mapping[str, str | None] | None = None) -> OrchestratorConfig:
    source = env if env is not None else os.environ
    problems: list[str] = []

    port = _parse_int(source, "PORT", 1, 65535, 8080, problems)
    service_token = _blank_none(source.get("SERVICE_TOKEN"))
    if not service_token:
        problems.append("SERVICE_TOKEN is required")

    job_retention_ms = _parse_int(source, "JOB_RETENTION_MS", 60_000, 86_400_000, 3_600_000, problems)
    llm_agent_timeout_ms = _parse_int(source, "LLM_AGENT_TIMEOUT_MS", 1_000, 120_000, 45_000, problems)
    agent_wake_ms = _parse_int(source, "AGENT_WAKE_TIMEOUT_MS", 0, 180_000, 0, problems)
    agent_timeout_ms = _parse_int(
        source, "AGENT_TIMEOUT_MS", 1_000, 120_000, DEFAULT_AGENT_TIMEOUT_MS, problems
    )

    database_url = _blank_none(source.get("DATABASE_URL"))
    if database_url is not None and not _PG_URL_RE.match(database_url):
        problems.append("DATABASE_URL must be a postgres:// or postgresql:// URL")
    if _blank_none(source.get("NODE_ENV")) == "production" and database_url is None:
        problems.append("DATABASE_URL is required when NODE_ENV is production")

    metrics_token = _blank_none(source.get("METRICS_TOKEN"))
    if metrics_token is not None and len(metrics_token) < 16:
        problems.append("METRICS_TOKEN must be at least 16 characters")

    groq_accounts: dict[AgentKind, str] = {}
    for agent, env_key in (
        (AgentKind.SECURITY, "GROQ_ACCOUNT_SECURITY"),
        (AgentKind.PERFORMANCE, "GROQ_ACCOUNT_PERFORMANCE"),
        (AgentKind.LOGIC, "GROQ_ACCOUNT_LOGIC"),
        (AgentKind.DOCUMENTATION, "GROQ_ACCOUNT_DOCUMENTATION"),
    ):
        acct = _blank_none(source.get(env_key)) or DEFAULT_GROQ_ACCOUNT
        if not _ACCOUNT_RE.match(acct):
            problems.append(f"{env_key} must be a short lowercase name")
        groq_accounts[agent] = acct

    agent_urls: dict[AgentKind, str] = {}
    for agent in ALL_AGENTS:
        url = _blank_none(source.get(_URL_ENV[agent]))
        if url:
            agent_urls[agent] = url.rstrip("/")

    ctx_max = _parse_int(source, "CONTEXT_MAX_FINDINGS", 1, 100, 20, problems)
    ctx_timeout = _parse_int(source, "CONTEXT_TIMEOUT_MS", 500, 30_000, 5000, problems)
    ctx_min_sim = 0.8
    raw_sim = _blank_none(source.get("CONTEXT_MIN_SIMILARITY"))
    if raw_sim is not None:
        try:
            ctx_min_sim = float(raw_sim)
            if not (0.0 < ctx_min_sim <= 1.0):
                problems.append("CONTEXT_MIN_SIMILARITY must be in (0, 1]")
        except ValueError:
            problems.append("CONTEXT_MIN_SIMILARITY must be a number")

    if problems or service_token is None:
        raise OrchestratorConfigError(problems)

    return OrchestratorConfig(
        port=port,
        service_token=service_token,
        job_retention_ms=job_retention_ms,
        llm_agent_timeout_ms=llm_agent_timeout_ms,
        agent_wake_ms=agent_wake_ms,
        agent_timeout_ms=agent_timeout_ms,
        agent_urls=agent_urls,
        groq_accounts=groq_accounts,
        context=ContextConfig(max_findings=ctx_max, timeout_ms=ctx_timeout, min_similarity=ctx_min_sim),
        database_url=database_url,
        metrics_token=metrics_token,
    )
