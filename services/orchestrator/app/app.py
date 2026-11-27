from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import JSONResponse

from cs_contracts import (
    ALL_AGENTS,
    AgentHealthEntry,
    AgentHealthSnapshot,
    AgentKind,
    HealthStatus,
    ReviewJobRequest,
)
from cs_service_kit import (
    Logger,
    bad_request,
    check_dependency,
    configure_service_app,
    not_found,
    require_service_token,
)

from .agents import AgentCallError, AgentClientLike, wake_agent
from .jobs import ReviewJobController
from .metrics import OrchestratorMetrics

VALID_IDEMPOTENCY_KEY = re.compile(r"^[\x21-\x7e]{1,200}$")


def create_orchestrator_app(
    *,
    service_token: str,
    logger: Logger,
    controller: ReviewJobController,
    clients: dict[AgentKind, AgentClientLike],
    database_probe: Callable[[], Awaitable[None]] | None = None,
    metrics: OrchestratorMetrics | None = None,
    metrics_token: str | None = None,
    version: str = "1.0.0",
    wake_ms: int = 0,
    cache_ms: int = 30_000,
    health_timeout_ms: int = 2_000,
) -> FastAPI:
    app = FastAPI(title="Code-Sentinel Orchestrator", version=version)
    configure_service_app(
        app,
        logger=logger,
        metrics=metrics.base if metrics else None,
        metrics_token=metrics_token,
    )

    @app.get("/healthz")
    async def healthz() -> JSONResponse:
        if database_probe is None:
            return JSONResponse(status_code=200, content={"status": "ok", "version": version})
        db_state = await check_dependency(database_probe)
        status = "ok" if db_state == "ok" else "degraded"
        code = 200 if status == "ok" else 503
        return JSONResponse(
            status_code=code,
            content={"status": status, "version": version, "dependencies": {"database": db_state}},
        )

    internal = APIRouter(prefix="/internal/v1", dependencies=[Depends(require_service_token(service_token))])

    @internal.post("/review-jobs")
    async def create_review_job(request: Request, body: ReviewJobRequest) -> JSONResponse:
        idem = request.headers.get("idempotency-key")
        if idem is not None and not VALID_IDEMPOTENCY_KEY.match(idem):
            raise bad_request("invalid_header", "Idempotency-Key must be 1..200 visible ASCII characters")
        req_id = str(getattr(request.state, "request_id", ""))
        job, created = await controller.create_job(body, idempotency_key=idem, request_id=req_id)
        return JSONResponse(status_code=202 if created else 200, content=job.to_wire())

    @internal.get("/review-jobs/{job_id}")
    async def get_review_job(job_id: UUID) -> JSONResponse:
        job = await controller.get_job(job_id)
        if job is None:
            raise not_found("not_found", f"Review job {job_id} not found")
        return JSONResponse(status_code=200, content=job.to_wire())

    @internal.post("/review-jobs/{job_id}/cancel")
    async def cancel_review_job(job_id: UUID) -> JSONResponse:
        job = await controller.cancel_job(job_id)
        if job is None:
            raise not_found("not_found", f"Review job {job_id} not found")
        return JSONResponse(status_code=200, content=job.to_wire())

    cached_snapshot: tuple[float, AgentHealthSnapshot] | None = None
    waking: set[AgentKind] = set()
    failed_wake: set[AgentKind] = set()

    async def _wake_bg(agent: AgentKind, client: AgentClientLike) -> None:
        nonlocal cached_snapshot
        ok = await wake_agent(client, wake_ms)
        waking.discard(agent)
        if ok:
            failed_wake.discard(agent)
        else:
            failed_wake.add(agent)
        cached_snapshot = None

    @internal.get("/agents/health")
    async def agents_health() -> JSONResponse:
        nonlocal cached_snapshot
        now_ms = time.monotonic() * 1000.0
        if cached_snapshot is not None and (now_ms - cached_snapshot[0]) < cache_ms:
            return JSONResponse(status_code=200, content=cached_snapshot[1].to_wire())

        async def _check_one(agent: AgentKind) -> AgentHealthEntry:
            client = clients.get(agent)
            if client is None:
                return AgentHealthEntry(agent=agent, status=HealthStatus.UNAVAILABLE)
            started = time.perf_counter()
            try:
                h = await client.health(timeout_ms=health_timeout_ms)
                failed_wake.discard(agent)
                return AgentHealthEntry(
                    agent=agent,
                    status=h.status,
                    latency_ms=round((time.perf_counter() - started) * 1000),
                    version=h.version,
                )
            except AgentCallError as exc:
                sleeping = wake_ms > 0 and exc.kind == "timed_out" and agent not in failed_wake
                if not sleeping:
                    return AgentHealthEntry(agent=agent, status=HealthStatus.UNAVAILABLE)
                if agent not in waking:
                    waking.add(agent)
                    asyncio.create_task(_wake_bg(agent, client))
                return AgentHealthEntry(agent=agent, status=HealthStatus.UNAVAILABLE, asleep=True)

        entries = list(await asyncio.gather(*(_check_one(a) for a in ALL_AGENTS)))
        snapshot = AgentHealthSnapshot(checked_at=datetime.now(UTC), agents=entries)
        cached_snapshot = (now_ms, snapshot)
        if metrics is not None:
            metrics.record_health(snapshot)
        return JSONResponse(status_code=200, content=snapshot.to_wire())

    app.include_router(internal)
    return app
