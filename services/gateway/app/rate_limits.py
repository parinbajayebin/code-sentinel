from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass

from cs_service_kit import HttpError


@dataclass
class SlidingWindowLimiter:
    limit: int
    window_s: float

    def __post_init__(self) -> None:
        self._hits: dict[str, deque[float]] = {}

    def check(self, key: str, *, cost: int = 1) -> None:
        now = time.monotonic()
        cutoff = now - self.window_s
        q = self._hits.setdefault(key, deque())
        while q and q[0] <= cutoff:
            q.popleft()
        if len(q) + cost > self.limit:
            raise HttpError(429, "rate_limited", "Too many requests; try again shortly")
        for _ in range(cost):
            q.append(now)


class GatewayRateLimits:
    def __init__(
        self,
        *,
        webhook_per_min: int = 120,
        user_per_min: int = 120,
        write_per_min: int = 30,
        failed_auth_per_15m: int = 60,
    ) -> None:
        self.webhook = SlidingWindowLimiter(webhook_per_min, 60.0)
        self.user = SlidingWindowLimiter(user_per_min, 60.0)
        self.write = SlidingWindowLimiter(write_per_min, 60.0)
        self.failed_auth = SlidingWindowLimiter(failed_auth_per_15m, 900.0)
