from __future__ import annotations

import math
import time
from collections.abc import Callable
from dataclasses import dataclass

MINUTE_MS = 60_000.0
DAY_MS = 86_400_000.0


@dataclass(frozen=True)
class QuotaLimits:
    requests_per_minute: int
    tokens_per_minute: int
    requests_per_day: int
    tokens_per_day: int | None = None


@dataclass(frozen=True)
class QuotaCost:
    requests: int
    tokens: int


@dataclass(frozen=True)
class Reservation:
    id: int
    cost: QuotaCost


@dataclass(frozen=True)
class ReserveOk:
    ok: bool
    reservation: Reservation


@dataclass(frozen=True)
class ReserveBlocked:
    ok: bool
    retry_at_ms: float | None


@dataclass
class _Entry:
    id: int
    at_ms: float
    requests: int
    tokens: int


@dataclass(frozen=True)
class _Window:
    span_ms: float
    field: str
    limit: int


class QuotaBudget:
    """Sliding 60s and rolling 24h quota tracker with reserve/settle/release."""

    def __init__(
        self,
        limits: QuotaLimits,
        *,
        headroom: float = 0.8,
        now_ms: Callable[[], float] | None = None,
    ) -> None:
        def allowed(limit: int) -> int:
            return max(1, math.floor(limit * headroom))

        self._windows: list[_Window] = [
            _Window(MINUTE_MS, "requests", allowed(limits.requests_per_minute)),
            _Window(MINUTE_MS, "tokens", allowed(limits.tokens_per_minute)),
            _Window(DAY_MS, "requests", allowed(limits.requests_per_day)),
        ]
        if limits.tokens_per_day is not None:
            self._windows.append(_Window(DAY_MS, "tokens", allowed(limits.tokens_per_day)))
        self._now_ms = now_ms or (lambda: time.time() * 1000.0)
        self._entries: list[_Entry] = []
        self._next_id = 1

    def _prune(self, now: float) -> None:
        cutoff = now - DAY_MS
        self._entries = [e for e in self._entries if e.at_ms > cutoff]

    def try_reserve(self, cost: QuotaCost) -> ReserveOk | ReserveBlocked:
        now = self._now_ms()
        self._prune(now)

        retry_at = now
        for window in self._windows:
            cost_val = cost.requests if window.field == "requests" else cost.tokens
            if cost_val > window.limit:
                return ReserveBlocked(ok=False, retry_at_ms=None)
            in_win = [e for e in self._entries if e.at_ms > now - window.span_ms]
            used = sum(e.requests if window.field == "requests" else e.tokens for e in in_win)
            excess = used + cost_val - window.limit
            if excess <= 0:
                continue
            for entry in in_win:
                excess -= entry.requests if window.field == "requests" else entry.tokens
                if excess <= 0:
                    retry_at = max(retry_at, entry.at_ms + window.span_ms + 1.0)
                    break

        if retry_at > now:
            return ReserveBlocked(ok=False, retry_at_ms=retry_at)

        res_id = self._next_id
        self._next_id += 1
        res = Reservation(id=res_id, cost=cost)
        self._entries.append(_Entry(id=res_id, at_ms=now, requests=cost.requests, tokens=cost.tokens))
        return ReserveOk(ok=True, reservation=res)

    def settle(self, reservation: Reservation, actual_tokens: int) -> None:
        for entry in self._entries:
            if entry.id == reservation.id:
                entry.tokens = max(0, actual_tokens)
                return

    def charge(self, cost: QuotaCost) -> None:
        now = self._now_ms()
        self._prune(now)
        res_id = self._next_id
        self._next_id += 1
        self._entries.append(_Entry(id=res_id, at_ms=now, requests=cost.requests, tokens=cost.tokens))

    def release(self, reservation: Reservation) -> None:
        self._entries = [e for e in self._entries if e.id != reservation.id]

    def remaining_share(self) -> float:
        now = self._now_ms()
        self._prune(now)
        shares: list[float] = []
        for window in self._windows:
            in_win = [e for e in self._entries if e.at_ms > now - window.span_ms]
            used = sum(e.requests if window.field == "requests" else e.tokens for e in in_win)
            shares.append(max(0.0, 1.0 - used / window.limit))
        return min(shares) if shares else 1.0
