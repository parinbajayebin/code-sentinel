from __future__ import annotations

import json
from typing import Any

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from cs_contracts import (
    AgentReviewRequest,
    Capabilities,
    Health,
    HealthStatus,
)
from cs_llm import LlmClient, LlmUnavailableError
from cs_service_kit import (
    HttpError,
    Logger,
    configure_service_app,
    create_metrics,
    require_service_token,
)

from .agent import HealthCheckFn, ReviewAgent
from .llm_pass import LlmPassError
from .review import run_review


async def _check_health(
    agent: ReviewAgent,
    llm: LlmClient | None,
    health_check: HealthCheckFn | None,
) -> Health:
    checks: dict[str, HealthStatus] = {}
    if health_check is not None:
        try:
            checks.update(await health_check())
        except Exception:
            checks = {"agent": HealthStatus.UNAVAILABLE}
    if agent.uses_llm:
        checks["llmProvider"] = HealthStatus.OK if llm is not None else HealthStatus.DEGRADED
    values = list(checks.values())
    if HealthStatus.UNAVAILABLE in values:
        status = HealthStatus.UNAVAILABLE
    elif HealthStatus.DEGRADED in values:
        status = HealthStatus.DEGRADED
    else:
        status = HealthStatus.OK
    return Health(
        status=status,
        version=agent.version,
        checks={k: str(v.value if hasattr(v, "value") else v) for k, v in checks.items()} if checks else None,
    )


def create_agent_app(
    *,
    agent: ReviewAgent,
    service_token: str,
    logger: Logger,
    llm: LlmClient | None = None,
    metrics_token: str | None = None,
    health_check: HealthCheckFn | None = None,
) -> FastAPI:
    app = FastAPI(title=f"Code-Sentinel {agent.kind.value} agent", version=agent.version)
    metrics = create_metrics(f"{agent.kind.value}-agent")
    configure_service_app(app, logger=logger, metrics=metrics, metrics_token=metrics_token)

    @app.get("/healthz")
    async def healthz() -> JSONResponse:
        health = await _check_health(agent, llm, health_check)
        code = 503 if health.status == HealthStatus.UNAVAILABLE else 200
        return JSONResponse(status_code=code, content=health.to_wire())

    @app.get("/v1/capabilities")
    async def capabilities() -> JSONResponse:
        caps = Capabilities(
            agent=agent.kind,
            version=agent.version,
            languages=agent.languages,
            uses_llm=agent.uses_llm,
            produces_deterministic_fixes=agent.produces_deterministic_fixes,
            max_diff_bytes=agent.max_diff_bytes,
            max_file_tokens=agent.max_file_tokens,
            rules=agent.rules,
        )
        return JSONResponse(status_code=200, content=caps.to_wire())

    auth_dep = require_service_token(service_token)

    @app.post("/v1/review", dependencies=[Depends(auth_dep)])
    async def review(request: Request) -> JSONResponse:
        raw_body = await request.body()
        if len(raw_body) > agent.max_diff_bytes:
            raise HttpError(413, "payload_too_large", "Request body exceeds maxDiffBytes")
        try:
            payload: Any = json.loads(raw_body.decode("utf-8"))
        except Exception as exc:
            raise HttpError(400, "invalid_body", "Request body must be valid JSON") from exc

        try:
            review_req = AgentReviewRequest.model_validate(payload)
        except ValidationError as exc:
            raise HttpError(
                400, "invalid_body", "Request body failed validation", {"issues": exc.errors()}
            ) from exc

        req_id = str(getattr(request.state, "request_id", ""))
        child_logger = logger.child({"requestId": req_id, "reviewId": str(review_req.review_id)})
        try:
            response = await run_review(
                agent,
                review_req,
                request_id=req_id,
                logger=child_logger,
                llm=llm,
            )
            return JSONResponse(status_code=200, content=response.to_wire())
        except LlmUnavailableError as exc:
            raise HttpError(
                503, "llm_unavailable", f"LLM provider {exc.provider} is not configured on this agent"
            ) from exc
        except LlmPassError as exc:
            logger.warn(
                "required llm pass failed", {"reviewId": str(review_req.review_id), "reason": str(exc)}
            )
            raise HttpError(503, "llm_failed", f"The agent's LLM call failed: {exc}") from exc

    return app
