from __future__ import annotations

import json
import re
import sys
import traceback
from datetime import UTC, datetime
from typing import Any, Protocol

SENSITIVE_KEY = re.compile(r"authorization|cookie|secret|signature|token", re.IGNORECASE)
REDACTED = "[redacted]"


class LogStream(Protocol):
    def write(self, chunk: str) -> Any: ...


def _redact_value(value: Any) -> Any:
    if isinstance(value, BaseException):
        return {
            "name": type(value).__name__,
            "message": str(value),
            "stack": "".join(traceback.format_exception(type(value), value, value.__traceback__)),
        }
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    if isinstance(value, dict):
        return redact_fields(value)
    return value


def redact_fields(fields: dict[str, Any]) -> dict[str, Any]:
    """Replaces sensitive values with [redacted] at any depth."""
    result: dict[str, Any] = {}
    for key, value in fields.items():
        result[key] = REDACTED if SENSITIVE_KEY.search(key) else _redact_value(value)
    return result


class Logger:
    """Structured JSON logger; request/response bodies are never logged."""

    def __init__(self, stream: LogStream | None = None, base: dict[str, Any] | None = None) -> None:
        self._stream = stream or sys.stdout
        self._base = dict(base or {})

    def _write(self, level: str, message: str, fields: dict[str, Any] | None = None) -> None:
        core = {
            "level": level,
            "time": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "message": message,
        }
        merged = {**self._base, **(fields or {})}
        line = {**core, **redact_fields(merged), **core}
        self._stream.write(json.dumps(line, default=str) + "\n")

    def info(self, message: str, fields: dict[str, Any] | None = None) -> None:
        self._write("info", message, fields)

    def warn(self, message: str, fields: dict[str, Any] | None = None) -> None:
        self._write("warn", message, fields)

    def error(self, message: str, fields: dict[str, Any] | None = None) -> None:
        self._write("error", message, fields)

    def child(self, fields: dict[str, Any]) -> Logger:
        return Logger(stream=self._stream, base={**self._base, **fields})


class _NoopLogger(Logger):
    def _write(self, level: str, message: str, fields: dict[str, Any] | None = None) -> None:
        return

    def child(self, fields: dict[str, Any]) -> Logger:
        return self


noop_logger = _NoopLogger()
