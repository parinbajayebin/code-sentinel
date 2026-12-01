from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import FastAPI

from cs_service_kit import Logger, ServiceMetrics, configure_service_app, create_metrics

from .auth import Authenticator, StepUpPolicy, SupabaseTokenVerifier
from .config import GatewayConfig
from .github_client import GitHubClient, HttpGitHubUserClient, InstallationSync
from .github_ops import ReviewPublisher
from .orchestrator_client import OrchestratorClientLike
from .rate_limits import GatewayRateLimits
from .routes import create_gateway_routers
from .webhooks import create_webhook_router


def create_gateway_app(
    *,
    config: GatewayConfig,
    logger: Logger,
    orchestrator: OrchestratorClientLike,
    github: GitHubClient,
    stores: Any,
    supabase_verifier: SupabaseTokenVerifier | None = None,
    database_probe: Callable[[], Awaitable[None]] | None = None,
    github_link: tuple[HttpGitHubUserClient, InstallationSync] | None = None,
    publisher: ReviewPublisher | None = None,
    version: str = "1.0.0",
    metrics: ServiceMetrics | None = None,
) -> FastAPI:
    app = FastAPI(title="Code-Sentinel API Gateway", version=version)
    svc_metrics = metrics or create_metrics("gateway")
    configure_service_app(
        app,
        logger=logger,
        metrics=svc_metrics,
        metrics_token=config.metrics_token,
    )

    rl = GatewayRateLimits(
        webhook_per_min=config.rate_limits.webhook_per_minute,
        user_per_min=config.rate_limits.user_per_minute,
        write_per_min=config.rate_limits.write_per_minute,
        failed_auth_per_15m=config.rate_limits.failed_auth_per_15_minutes,
    )
    auth = Authenticator(
        sessions=stores,
        users=stores,
        supabase=supabase_verifier,
        logger=logger,
    )
    step_up = StepUpPolicy(minutes=config.mfa_step_up_minutes)

    public_router, v1_router = create_gateway_routers(
        stores=stores,
        authenticator=auth,
        github=github,
        orchestrator=orchestrator,
        logger=logger,
        step_up=step_up,
        version=version,
        database_probe=database_probe,
        github_link=github_link,
        publisher=publisher,
        file_content_max_bytes=config.file_content_max_bytes,
        dashboard_url=config.dashboard_url,
        rate_limits=rl,
    )
    webhook_router = create_webhook_router(
        secret=config.github_webhook_secret,
        stores=stores,
        github=github,
        orchestrator=orchestrator,
        logger=logger,
        publisher=publisher,
        file_content_max_bytes=config.file_content_max_bytes,
        dashboard_url=config.dashboard_url,
        rate_limits=rl,
    )

    app.include_router(public_router)
    app.include_router(webhook_router)
    app.include_router(v1_router)
    return app
