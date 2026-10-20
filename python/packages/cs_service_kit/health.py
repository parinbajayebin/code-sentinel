from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any, Literal


async def check_dependency(
    probe: Callable[[], Awaitable[Any]], timeout_ms: int = 2000
) -> Literal["ok", "unavailable"]:
    """Runs a dependency health check with timeout, returning 'ok' or 'unavailable'."""
    try:
        await asyncio.wait_for(probe(), timeout=timeout_ms / 1000.0)
        return "ok"
    except Exception:
        return "unavailable"
