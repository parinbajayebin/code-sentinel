from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from .errors import HttpError
from .logger import Logger
from .metrics import ServiceMetrics
from .request_id import RequestContextMiddleware, resolve_request_id


def _request_id_from(request: Request) -> str:
    rid = getattr(request.state, "request_id", None)
    if isinstance(rid, str) and rid:
        return rid
    return resolve_request_id(request.headers.get("X-Request-Id"))


def install_error_handlers(app: FastAPI, logger: Logger) -> None:
    """Installs OpenAPI ApiError handlers echoing X-Request-Id."""

    @app.exception_handler(HttpError)
    async def handle_http_error(request: Request, exc: HttpError) -> JSONResponse:
        rid = _request_id_from(request)
        body: dict[str, Any] = {"code": exc.code, "message": exc.message, "requestId": rid}
        if exc.details is not None:
            body["details"] = exc.details
        return JSONResponse(status_code=exc.status, content=body, headers={"X-Request-Id": rid})

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        rid = _request_id_from(request)
        return JSONResponse(
            status_code=400,
            content={
                "code": "invalid_body",
                "message": "Request body failed validation",
                "details": {"issues": exc.errors()},
                "requestId": rid,
            },
            headers={"X-Request-Id": rid},
        )

    @app.exception_handler(StarletteHTTPException)
    async def handle_starlette_http(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        rid = _request_id_from(request)
        code = "not_found" if exc.status_code == 404 else "http_error"
        message = str(exc.detail) if exc.detail else f"HTTP {exc.status_code}"
        if exc.status_code == 404:
            message = f"No route for {request.method} {request.url.path}"
        return JSONResponse(
            status_code=exc.status_code,
            content={"code": code, "message": message, "requestId": rid},
            headers={"X-Request-Id": rid},
        )

    @app.exception_handler(Exception)
    async def handle_unhandled(request: Request, exc: Exception) -> JSONResponse:
        rid = _request_id_from(request)
        logger.error("unhandled error", {"requestId": rid, "error": exc})
        return JSONResponse(
            status_code=500,
            content={"code": "internal_error", "message": "Internal server error", "requestId": rid},
            headers={"X-Request-Id": rid},
        )


def configure_service_app(
    app: FastAPI,
    *,
    logger: Logger,
    metrics: ServiceMetrics | None = None,
    metrics_token: str | None = None,
) -> FastAPI:
    """Applies standard middleware, metrics, and ApiError exception handlers."""
    app.add_middleware(RequestContextMiddleware, logger=logger)
    if metrics is not None:
        app.add_middleware(metrics.middleware_cls())
        app.include_router(metrics.router(metrics_token))
    install_error_handlers(app, logger)
    return app
