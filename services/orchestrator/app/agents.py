from __future__ import annotations

import asyncio
import time
from typing import Any, Literal, Protocol

import httpx

from cs_contracts import AgentKind, AgentReviewRequest, AgentReviewResponse, Health

AgentErrorKind = Literal["timed_out", "http", "invalid_response", "network"]


class AgentCallError(Exception):
    def __init__(
        self,
        message: str,
        *,
        agent: AgentKind,
        kind: AgentErrorKind,
        latency_ms: int,
        status: int | None = None,
    ) -> None:
        super().__init__(message)
        self.agent = agent
        self.kind = kind
        self.latency_ms = latency_ms
        self.status = status


class AgentClientLike(Protocol):
    agent: AgentKind

    async def review(
        self,
        request: AgentReviewRequest,
        *,
        request_id: str | None = None,
        timeout_ms: int | None = None,
    ) -> AgentReviewResponse: ...

    async def health(self, *, timeout_ms: int | None = None) -> Health: ...


class AgentClient:
    """Async HTTP client for one agent service speaking agent.yaml."""

    def __init__(
        self,
        *,
        agent: AgentKind,
        base_url: str,
        timeout_ms: int,
        service_token: str | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.agent = agent
        self.base_url = base_url.rstrip("/")
        self.timeout_ms = timeout_ms
        self.service_token = service_token
        self._client = client

    async def review(
        self,
        request: AgentReviewRequest,
        *,
        request_id: str | None = None,
        timeout_ms: int | None = None,
    ) -> AgentReviewResponse:
        data = await self._send(
            "POST",
            "/v1/review",
            body=request.to_wire(),
            request_id=request_id,
            timeout_ms=timeout_ms,
        )
        try:
            parsed = AgentReviewResponse.model_validate(data)
        except Exception as exc:
            raise AgentCallError(
                f"{self.agent.value} agent sent an invalid body for POST /v1/review",
                agent=self.agent,
                kind="invalid_response",
                latency_ms=0,
            ) from exc
        if parsed.agent != self.agent:
            raise AgentCallError(
                f"body does not belong to the {self.agent.value} agent",
                agent=self.agent,
                kind="invalid_response",
                latency_ms=0,
            )
        return parsed

    async def health(self, *, timeout_ms: int | None = None) -> Health:
        data = await self._send(
            "GET",
            "/healthz",
            timeout_ms=timeout_ms,
            accept_statuses=(503,),
        )
        try:
            return Health.model_validate(data)
        except Exception as exc:
            raise AgentCallError(
                f"{self.agent.value} agent sent an invalid body for GET /healthz",
                agent=self.agent,
                kind="invalid_response",
                latency_ms=0,
            ) from exc

    async def _send(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        request_id: str | None = None,
        timeout_ms: int | None = None,
        accept_statuses: tuple[int, ...] = (),
    ) -> Any:
        started = time.perf_counter()

        def elapsed() -> int:
            return round((time.perf_counter() - started) * 1000)

        headers: dict[str, str] = {"Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if self.service_token:
            headers["Authorization"] = f"Bearer {self.service_token}"
        if request_id:
            headers["X-Request-Id"] = request_id

        timeout_s = max(0.05, (timeout_ms or self.timeout_ms) / 1000.0)
        url = f"{self.base_url}{path}"
        try:
            if self._client is not None:
                resp = await self._client.request(method, url, headers=headers, json=body, timeout=timeout_s)
            else:
                async with httpx.AsyncClient() as c:
                    resp = await c.request(method, url, headers=headers, json=body, timeout=timeout_s)
        except httpx.TimeoutException as exc:
            raise AgentCallError(
                f"{self.agent.value} agent did not answer {method} {path} in time",
                agent=self.agent,
                kind="timed_out",
                latency_ms=elapsed(),
            ) from exc
        except httpx.HTTPError as exc:
            raise AgentCallError(
                f"{self.agent.value} agent unreachable on {method} {path}",
                agent=self.agent,
                kind="network",
                latency_ms=elapsed(),
            ) from exc

        if resp.status_code >= 400 and resp.status_code not in accept_statuses:
            raise AgentCallError(
                f"{self.agent.value} agent returned HTTP {resp.status_code} for {method} {path}",
                agent=self.agent,
                kind="http",
                status=resp.status_code,
                latency_ms=elapsed(),
            )
        try:
            return resp.json()
        except Exception as exc:
            raise AgentCallError(
                f"{self.agent.value} agent sent invalid JSON for {method} {path}",
                agent=self.agent,
                kind="invalid_response",
                latency_ms=elapsed(),
            ) from exc


async def wake_agent(client: AgentClientLike, wake_ms: int) -> bool:
    deadline = time.monotonic() + (wake_ms / 1000.0)
    while True:
        remaining_ms = int((deadline - time.monotonic()) * 1000)
        if remaining_ms <= 0:
            return False
        try:
            await client.health(timeout_ms=remaining_ms)
            return True
        except Exception:
            delay_s = min(2.0, max(0.0, deadline - time.monotonic()))
            if delay_s <= 0:
                return False
            await asyncio.sleep(delay_s)
