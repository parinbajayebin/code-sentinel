from __future__ import annotations

from typing import Any


class HttpError(Exception):
    """Maps directly to an OpenAPI ApiError JSON response."""

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details


def bad_request(code: str, message: str, details: dict[str, Any] | None = None) -> HttpError:
    return HttpError(400, code, message, details)


def unauthorized(code: str, message: str) -> HttpError:
    return HttpError(401, code, message)


def forbidden(code: str, message: str) -> HttpError:
    return HttpError(403, code, message)


def not_found(code: str, message: str) -> HttpError:
    return HttpError(404, code, message)


def unprocessable(code: str, message: str, details: dict[str, Any] | None = None) -> HttpError:
    return HttpError(422, code, message, details)


def bad_gateway(code: str, message: str, details: dict[str, Any] | None = None) -> HttpError:
    return HttpError(502, code, message, details)
