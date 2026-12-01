from __future__ import annotations

from typing import Any, Literal, Protocol
from uuid import UUID

import httpx

from cs_contracts import AgentHealthSnapshot, Health, ReviewJob, ReviewJobRequest


class OrchestratorCallError(Exception):
    def __init__(
        self,
        message: str,
        *,
        kind: Literal["timed_out", "http", "invalid_response", "network"],
        status: int | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.status = status


class OrchestratorClientLike(Protocol):
    async def health(self) -> Health: ...
    async def agents_health(self) -> AgentHealthSnapshot: ...
    async def create_review_job(
        self,
        request: ReviewJobRequest,
        *,
        idempotency_key: str | None = None,
        request_id: str | None = None,
    ) -> tuple[ReviewJob, bool]: ...
    async def get_review_job(self, job_id: UUID, *, request_id: str | None = None) -> ReviewJob: ...
    async def cancel_review_job(self, job_id: UUID, *, request_id: str | None = None) -> ReviewJob: ...


class OrchestratorClient:
    def __init__(
        self,
        *,
        base_url: str,
        service_token: str,
        timeout_ms: int = 5000,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._token = service_token
        self._timeout_s = max(0.5, timeout_ms / 1000.0)
        self._client = client

    async def health(self) -> Health:
        data, _ = await self._request("GET", "/healthz", auth=False, accept_statuses=(503,))
        return Health.model_validate(data)

    async def agents_health(self) -> AgentHealthSnapshot:
        data, _ = await self._request("GET", "/internal/v1/agents/health")
        return AgentHealthSnapshot.model_validate(data)

    async def create_review_job(
        self,
        request: ReviewJobRequest,
        *,
        idempotency_key: str | None = None,
        request_id: str | None = None,
    ) -> tuple[ReviewJob, bool]:
        headers: dict[str, str] = {}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        data, status = await self._request(
            "POST",
            "/internal/v1/review-jobs",
            body=request.to_wire(),
            headers=headers,
            request_id=request_id,
        )
        return ReviewJob.model_validate(data), status == 202

    async def get_review_job(self, job_id: UUID, *, request_id: str | None = None) -> ReviewJob:
        data, _ = await self._request("GET", f"/internal/v1/review-jobs/{job_id}", request_id=request_id)
        return ReviewJob.model_validate(data)

    async def cancel_review_job(self, job_id: UUID, *, request_id: str | None = None) -> ReviewJob:
        data, _ = await self._request(
            "POST", f"/internal/v1/review-jobs/{job_id}/cancel", request_id=request_id
        )
        return ReviewJob.model_validate(data)

    async def _request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        request_id: str | None = None,
        auth: bool = True,
        accept_statuses: tuple[int, ...] = (),
    ) -> tuple[Any, int]:
        req_headers = {"Accept": "application/json", **(headers or {})}
        if body is not None:
            req_headers["Content-Type"] = "application/json"
        if auth:
            req_headers["Authorization"] = f"Bearer {self._token}"
        if request_id:
            req_headers["X-Request-Id"] = request_id
        url = f"{self._base_url}{path}"
        try:
            if self._client is not None:
                resp = await self._client.request(
                    method, url, headers=req_headers, json=body, timeout=self._timeout_s
                )
            else:
                async with httpx.AsyncClient() as c:
                    resp = await c.request(
                        method, url, headers=req_headers, json=body, timeout=self._timeout_s
                    )
        except httpx.TimeoutException as exc:
            raise OrchestratorCallError(
                f"orchestrator timed out on {method} {path}", kind="timed_out"
            ) from exc
        except httpx.HTTPError as exc:
            raise OrchestratorCallError(
                f"orchestrator unreachable on {method} {path}", kind="network"
            ) from exc

        if resp.status_code >= 400 and resp.status_code not in accept_statuses:
            raise OrchestratorCallError(
                f"orchestrator returned HTTP {resp.status_code} for {method} {path}",
                kind="http",
                status=resp.status_code,
            )
        try:
            return resp.json(), resp.status_code
        except Exception as exc:
            raise OrchestratorCallError(
                "orchestrator returned invalid JSON", kind="invalid_response"
            ) from exc
