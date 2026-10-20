from __future__ import annotations

import hashlib
import hmac
import re
from collections.abc import Callable

from fastapi import Request

from .errors import unauthorized

BEARER_RE = re.compile(r"^Bearer (.+)$")


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8")).digest()


def verify_service_token(header: str | None, expected_token: str) -> None:
    if header is None:
        raise unauthorized("unauthenticated", "A service token is required")
    match = BEARER_RE.match(header)
    if not match:
        raise unauthorized("unauthenticated", "A service token is required")
    if not hmac.compare_digest(_digest(match.group(1)), _digest(expected_token)):
        raise unauthorized("invalid_credentials", "The service token is not valid")


def require_service_token(service_token: str) -> Callable[[Request], None]:
    """FastAPI dependency enforcing Authorization: Bearer <SERVICE_TOKEN>."""

    def _dependency(request: Request) -> None:
        verify_service_token(request.headers.get("authorization"), service_token)

    return _dependency
