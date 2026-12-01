from __future__ import annotations

import base64
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlparse

from cs_contracts import DEFAULT_MFA_STEP_UP_MINUTES

DEFAULT_FILE_CONTENT_MAX_BYTES = 36_000
_PG_URL_RE = re.compile(r"^postgres(?:ql)?://\S+$")
_DEV_REPO_RE = re.compile(r"^[\w.-]+/[\w.-]+:\d+$")


@dataclass(frozen=True)
class RateLimitSettings:
    webhook_per_minute: int = 120
    user_per_minute: int = 120
    write_per_minute: int = 30
    failed_auth_per_15_minutes: int = 60


@dataclass(frozen=True)
class GithubAppConfig:
    app_id: int
    private_key_path: str


@dataclass(frozen=True)
class GithubLinkConfig:
    client_id: str
    client_secret: str
    field_encryption_key: str


@dataclass(frozen=True)
class DevRepositoryConfig:
    full_name: str
    github_repo_id: int


@dataclass(frozen=True)
class GatewayConfig:
    port: int
    orchestrator_url: str
    orchestrator_timeout_ms: int
    service_token: str
    github_webhook_secret: str
    seed: str
    review_poll_timeout_ms: int
    mfa_step_up_minutes: int
    file_content_max_bytes: int
    rate_limits: RateLimitSettings
    trust_proxy: int
    supabase_url: str | None = None
    dashboard_url: str | None = None
    database_url: str | None = None
    github_app: GithubAppConfig | None = None
    github_link: GithubLinkConfig | None = None
    dev_repository: DevRepositoryConfig | None = None
    metrics_token: str | None = None


class GatewayConfigError(Exception):
    def __init__(self, problems: list[str]) -> None:
        super().__init__(f"Invalid gateway configuration: {'; '.join(problems)}")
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


def _is_http_url(value: str) -> bool:
    parsed = urlparse(value)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def load_gateway_config(env: Mapping[str, str | None] | None = None) -> GatewayConfig:
    src = env if env is not None else os.environ
    problems: list[str] = []
    node_env = _blank_none(src.get("NODE_ENV"))

    port = _parse_int(src, "PORT", 1, 65535, 3000, problems)
    orch_url = _blank_none(src.get("ORCHESTRATOR_URL"))
    if not orch_url:
        problems.append("ORCHESTRATOR_URL is required")
    elif not _is_http_url(orch_url):
        problems.append("ORCHESTRATOR_URL must be an http or https URL")

    orch_timeout_ms = _parse_int(src, "ORCHESTRATOR_TIMEOUT_MS", 1000, 30_000, 5000, problems)
    poll_timeout_ms = _parse_int(src, "REVIEW_POLL_TIMEOUT_MS", 10_000, 1_800_000, 300_000, problems)
    mfa_minutes = _parse_int(src, "MFA_STEP_UP_MINUTES", 1, 60, DEFAULT_MFA_STEP_UP_MINUTES, problems)
    file_max_bytes = _parse_int(
        src, "FILE_CONTENT_MAX_BYTES", 0, 1_000_000, DEFAULT_FILE_CONTENT_MAX_BYTES, problems
    )
    trust_proxy = _parse_int(src, "TRUST_PROXY", 0, 10, 0, problems)

    rl = RateLimitSettings(
        webhook_per_minute=_parse_int(src, "RATE_LIMIT_WEBHOOK_PER_MIN", 1, 100_000, 120, problems),
        user_per_minute=_parse_int(src, "RATE_LIMIT_USER_PER_MIN", 1, 100_000, 120, problems),
        write_per_minute=_parse_int(src, "RATE_LIMIT_WRITE_PER_MIN", 1, 100_000, 30, problems),
        failed_auth_per_15_minutes=_parse_int(
            src, "RATE_LIMIT_FAILED_AUTH_PER_15_MIN", 1, 100_000, 60, problems
        ),
    )

    metrics_token = _blank_none(src.get("METRICS_TOKEN"))
    if metrics_token is not None and len(metrics_token) < 16:
        problems.append("METRICS_TOKEN must be at least 16 characters")

    service_token = _blank_none(src.get("SERVICE_TOKEN"))
    if not service_token:
        problems.append("SERVICE_TOKEN is required")

    webhook_secret = _blank_none(src.get("GITHUB_WEBHOOK_SECRET"))
    if not webhook_secret:
        problems.append("GITHUB_WEBHOOK_SECRET is required")
    elif len(webhook_secret) < 16:
        problems.append("GITHUB_WEBHOOK_SECRET must be at least 16 characters")

    supabase_url = _blank_none(src.get("SUPABASE_URL"))
    if supabase_url is not None:
        if not _is_http_url(supabase_url):
            problems.append("SUPABASE_URL must be an http or https URL")
        else:
            supabase_url = supabase_url.rstrip("/")

    dashboard_url = _blank_none(src.get("DASHBOARD_URL"))
    if dashboard_url is not None:
        if not _is_http_url(dashboard_url):
            problems.append("DASHBOARD_URL must be an http or https URL")
        else:
            dashboard_url = dashboard_url.rstrip("/")

    seed = _blank_none(src.get("GATEWAY_SEED")) or "none"
    if seed not in ("none", "dev"):
        problems.append("GATEWAY_SEED must be 'none' or 'dev'")

    database_url = _blank_none(src.get("DATABASE_URL"))
    if database_url is not None and not _PG_URL_RE.match(database_url):
        problems.append("DATABASE_URL must be a postgres:// or postgresql:// URL")

    if node_env == "production":
        if seed == "dev":
            problems.append("GATEWAY_SEED must be none when NODE_ENV is production")
        if database_url is None:
            problems.append("DATABASE_URL is required when NODE_ENV is production")
        if supabase_url is None:
            problems.append("SUPABASE_URL is required when NODE_ENV is production")
    elif database_url is not None and seed == "dev":
        problems.append("GATEWAY_SEED must be none when DATABASE_URL is set")

    raw_app_id = _blank_none(src.get("GITHUB_APP_ID"))
    key_path = _blank_none(src.get("GITHUB_PRIVATE_KEY_PATH"))
    app_id: int | None = None
    if raw_app_id is not None:
        try:
            app_id = int(raw_app_id)
            if app_id <= 0:
                problems.append("GITHUB_APP_ID must be positive")
        except ValueError:
            problems.append("GITHUB_APP_ID must be an integer")
    if (raw_app_id is None) != (key_path is None):
        problems.append("GITHUB_APP_ID must be set together with GITHUB_PRIVATE_KEY_PATH")

    client_id = _blank_none(src.get("GITHUB_APP_CLIENT_ID"))
    client_secret = _blank_none(src.get("GITHUB_APP_CLIENT_SECRET"))
    enc_key = _blank_none(src.get("FIELD_ENCRYPTION_KEY"))
    if client_secret is not None and len(client_secret) < 20:
        problems.append("GITHUB_APP_CLIENT_SECRET must be at least 20 characters")
    if enc_key is not None:
        try:
            if len(base64.b64decode(enc_key)) != 32:
                problems.append("FIELD_ENCRYPTION_KEY must be 32 bytes, base64-encoded")
        except Exception:
            problems.append("FIELD_ENCRYPTION_KEY must be 32 bytes, base64-encoded")
    link_parts = [x for x in (client_id, client_secret, enc_key) if x is not None]
    if link_parts and len(link_parts) != 3:
        problems.append(
            "GITHUB_APP_CLIENT_ID must be set together with GITHUB_APP_CLIENT_SECRET and FIELD_ENCRYPTION_KEY"
        )

    if node_env == "production":
        if client_id is None:
            problems.append("GITHUB_APP_CLIENT_ID is required when NODE_ENV is production")
        if app_id is None:
            problems.append("GITHUB_APP_ID is required when NODE_ENV is production")

    dev_repo: DevRepositoryConfig | None = None
    raw_dev_repo = _blank_none(src.get("GATEWAY_DEV_REPOSITORY"))
    if raw_dev_repo is not None:
        if not _DEV_REPO_RE.match(raw_dev_repo):
            problems.append("GATEWAY_DEV_REPOSITORY must look like owner/name:githubRepoId")
        else:
            name, rid = raw_dev_repo.split(":")
            dev_repo = DevRepositoryConfig(full_name=name, github_repo_id=int(rid))

    if problems or not orch_url or not service_token or not webhook_secret:
        raise GatewayConfigError(problems)

    return GatewayConfig(
        port=port,
        orchestrator_url=orch_url.rstrip("/"),
        orchestrator_timeout_ms=orch_timeout_ms,
        service_token=service_token,
        github_webhook_secret=webhook_secret,
        seed=seed,
        review_poll_timeout_ms=poll_timeout_ms,
        mfa_step_up_minutes=mfa_minutes,
        file_content_max_bytes=file_max_bytes,
        rate_limits=rl,
        trust_proxy=trust_proxy,
        supabase_url=supabase_url,
        dashboard_url=dashboard_url,
        database_url=database_url,
        github_app=GithubAppConfig(app_id=app_id, private_key_path=key_path)
        if (app_id and key_path)
        else None,
        github_link=(
            GithubLinkConfig(client_id=client_id, client_secret=client_secret, field_encryption_key=enc_key)
            if (client_id and client_secret and enc_key)
            else None
        ),
        dev_repository=dev_repo,
        metrics_token=metrics_token,
    )
