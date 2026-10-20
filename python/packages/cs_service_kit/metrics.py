from __future__ import annotations

import time
from collections.abc import Awaitable, Callable

from fastapi import APIRouter, Depends, Request, Response
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)
from starlette.middleware.base import BaseHTTPMiddleware

from .service_auth import require_service_token

DEFAULT_BUCKETS = (0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0)


def _route_pattern(request: Request) -> str:
    route = request.scope.get("route")
    path = getattr(route, "path", None)
    return str(path) if isinstance(path, str) else "unmatched"


class ServiceMetrics:
    """Prometheus metrics container for one service."""

    def __init__(self, service: str) -> None:
        self.service = service
        self.registry = CollectorRegistry()
        self.request_duration = Histogram(
            "http_request_duration_seconds",
            "HTTP request duration by service, method, route pattern and status",
            labelnames=["service", "method", "route", "status"],
            buckets=DEFAULT_BUCKETS,
            registry=self.registry,
        )

    def counter(self, name: str, help_text: str, labelnames: tuple[str, ...] = ()) -> Counter:
        return Counter(name, help_text, labelnames=["service", *labelnames], registry=self.registry)

    def gauge(self, name: str, help_text: str, labelnames: tuple[str, ...] = ()) -> Gauge:
        return Gauge(name, help_text, labelnames=["service", *labelnames], registry=self.registry)

    def middleware_cls(self) -> type[BaseHTTPMiddleware]:
        metrics = self

        class _MetricsMiddleware(BaseHTTPMiddleware):
            async def dispatch(
                self, request: Request, call_next: Callable[[Request], Awaitable[Response]]
            ) -> Response:
                started = time.perf_counter()
                status_code = 500
                try:
                    response = await call_next(request)
                    status_code = response.status_code
                    return response
                finally:
                    elapsed = time.perf_counter() - started
                    metrics.request_duration.labels(
                        service=metrics.service,
                        method=request.method,
                        route=_route_pattern(request),
                        status=str(status_code),
                    ).observe(elapsed)

        return _MetricsMiddleware

    def router(self, metrics_token: str | None) -> APIRouter:
        router = APIRouter()
        if not metrics_token:
            return router

        auth_dep = require_service_token(metrics_token)

        @router.get("/metrics", dependencies=[Depends(auth_dep)])
        async def get_metrics() -> Response:
            payload = generate_latest(self.registry)
            return Response(content=payload, media_type=CONTENT_TYPE_LATEST)

        return router


def create_metrics(service: str) -> ServiceMetrics:
    return ServiceMetrics(service)
