from __future__ import annotations

import asyncio
import time
from urllib.parse import quote

import httpx

from .errors import LlmProviderError, LlmQuotaError
from .providers import GEMINI_BASE_URL, _gemini_retry_delay_ms, _http_error, _post_json
from .quota_budget import QuotaBudget, QuotaCost, ReserveBlocked
from .tokens import estimate_tokens


class GeminiEmbedder:
    """768-dim Gemini embeddings with QuotaBudget reservation."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        dimensions: int = 768,
        budget: QuotaBudget | None = None,
        base_url: str = GEMINI_BASE_URL,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._api_key = api_key
        self._model = model
        self._dimensions = dimensions
        self._budget = budget
        self._base_url = base_url.rstrip("/")
        self._client = client

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        return list(await asyncio.gather(*(self._embed(text) for text in texts)))

    async def _embed(self, text: str) -> list[float]:
        estimate = estimate_tokens(text)
        reservation = None
        if self._budget is not None:
            res = self._budget.try_reserve(QuotaCost(requests=1, tokens=estimate))
            if isinstance(res, ReserveBlocked):
                retry_ms = max(0, int(res.retry_at_ms - time.time() * 1000.0)) if res.retry_at_ms else None
                raise LlmQuotaError(
                    "gemini embedding quota is full", provider="gemini", retry_after_ms=retry_ms
                )
            reservation = res.reservation

        url = f"{self._base_url}/models/{quote(self._model, safe='')}:embedContent"
        payload = {"content": {"parts": [{"text": text}]}, "outputDimensionality": self._dimensions}
        headers = {"x-goog-api-key": self._api_key}
        try:
            if self._client is not None:
                resp = await _post_json(self._client, "gemini", url, headers, payload, timeout_s=30.0)
            else:
                async with httpx.AsyncClient() as c:
                    resp = await _post_json(c, "gemini", url, headers, payload, timeout_s=30.0)
            try:
                body = resp.json()
            except Exception:
                body = None
            if resp.status_code < 200 or resp.status_code >= 300:
                raise _http_error("gemini", resp.status_code, _gemini_retry_delay_ms(body))
            values = ((body or {}).get("embedding") or {}).get("values")
            if not isinstance(values, list) or len(values) != self._dimensions:
                raise LlmProviderError(
                    "gemini unexpected embedContent shape", provider="gemini", kind="invalid_response"
                )
            if reservation is not None and self._budget is not None:
                prompt_tokens = ((body or {}).get("usageMetadata") or {}).get("promptTokenCount")
                self._budget.settle(
                    reservation, int(prompt_tokens) if prompt_tokens is not None else estimate
                )
            return [float(v) for v in values]
        except Exception as exc:
            if (
                reservation is not None
                and self._budget is not None
                and isinstance(exc, LlmProviderError)
                and exc.kind in ("network", "aborted")
            ):
                self._budget.release(reservation)
            raise
