from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx

from .errors import InputTooLargeError, LlmBackendName, LlmProviderError, LlmProviderName, LlmUnavailableError
from .limits import LlmLimits
from .providers import CloudflareProvider, GeminiProvider, GroqProvider, LlmProvider, ProviderRequest
from .tokens import estimate_tokens

DEFAULT_GROQ_TIMEOUT_MS = 15_000.0
DEFAULT_MAX_CALL_MS = 60_000.0
MIN_FALLBACK_MS = 2_000.0


@dataclass(frozen=True)
class LlmRequest:
    system_prompt: str
    prompt: str
    schema_name: str
    response_schema: dict[str, Any]
    max_output_tokens: int | None = None
    temperature: float = 0.0


@dataclass(frozen=True)
class LlmResponse:
    text: str
    provider: LlmBackendName
    model: str
    prompt_tokens: int
    completion_tokens: int
    fallback_depth: int


def _should_fall_back(error: BaseException) -> bool:
    if not isinstance(error, LlmProviderError):
        return False
    if error.kind in ("rate_limited", "network", "timed_out"):
        return True
    if error.kind == "http":
        return (error.status or 0) >= 500
    return False


class LlmClient:
    """Calls assigned provider with fallback: Groq -> Gemini -> Cloudflare."""

    def __init__(
        self,
        *,
        groq: LlmProvider | None = None,
        gemini: LlmProvider | None = None,
        cloudflare: LlmProvider | None = None,
        max_input_tokens: int,
        max_output_tokens: int,
        groq_timeout_ms: float = DEFAULT_GROQ_TIMEOUT_MS,
        max_call_ms: float = DEFAULT_MAX_CALL_MS,
        now_ms: Callable[[], float] | None = None,
    ) -> None:
        self._providers: dict[LlmProviderName, LlmProvider] = {}
        if groq is not None:
            self._providers["groq"] = groq
        if gemini is not None:
            self._providers["gemini"] = gemini
        self._cloudflare = cloudflare
        self._max_input_tokens = max_input_tokens
        self._max_output_tokens = max_output_tokens
        self._groq_timeout_ms = groq_timeout_ms
        self._max_call_ms = max_call_ms
        self._now_ms = now_ms or (lambda: time.time() * 1000.0)

    def has(self, provider: LlmBackendName) -> bool:
        if provider == "cloudflare":
            return self._cloudflare is not None
        return provider in self._providers

    async def complete(
        self,
        request: LlmRequest,
        *,
        provider: LlmProviderName,
        deadline_at_ms: float | None = None,
    ) -> LlmResponse:
        input_tokens = estimate_tokens(request.system_prompt) + estimate_tokens(request.prompt)
        if input_tokens > self._max_input_tokens:
            raise InputTooLargeError(input_tokens, self._max_input_tokens)

        primary = self._providers.get(provider)
        if primary is None:
            raise LlmUnavailableError(provider)

        resolved = ProviderRequest(
            system_prompt=request.system_prompt,
            prompt=request.prompt,
            schema_name=request.schema_name,
            response_schema=request.response_schema,
            max_output_tokens=request.max_output_tokens or self._max_output_tokens,
            temperature=request.temperature,
        )

        chain: list[LlmProvider] = [primary]
        if provider == "groq" and "gemini" in self._providers:
            chain.append(self._providers["gemini"])
        if self._cloudflare is not None:
            chain.append(self._cloudflare)

        failure: BaseException | None = None
        for depth, candidate in enumerate(chain):
            if depth > 0 and (
                failure is None
                or not _should_fall_back(failure)
                or not self._has_time_for_fallback(deadline_at_ms)
            ):
                break
            timeout_s = self._call_timeout_s(deadline_at_ms, candidate.name)
            try:
                resp = await candidate.complete(resolved, timeout_s=timeout_s)
                return LlmResponse(
                    text=resp.text,
                    provider=resp.provider,
                    model=resp.model,
                    prompt_tokens=resp.prompt_tokens,
                    completion_tokens=resp.completion_tokens,
                    fallback_depth=depth,
                )
            except BaseException as exc:
                failure = exc
        assert failure is not None
        raise failure

    def _call_timeout_s(self, deadline_at_ms: float | None, provider: LlmBackendName) -> float:
        remaining = self._max_call_ms if deadline_at_ms is None else (deadline_at_ms - self._now_ms())
        cap = min(self._groq_timeout_ms, remaining) if provider == "groq" else remaining
        return max(1.0, cap) / 1000.0

    def _has_time_for_fallback(self, deadline_at_ms: float | None) -> bool:
        return deadline_at_ms is None or (deadline_at_ms - self._now_ms()) >= MIN_FALLBACK_MS


def create_llm_client(limits: LlmLimits, *, http_client: httpx.AsyncClient | None = None) -> LlmClient | None:
    if not limits.groq and not limits.gemini:
        return None
    return LlmClient(
        groq=GroqProvider(api_key=limits.groq.api_key, model=limits.groq.model, client=http_client)
        if limits.groq
        else None,
        gemini=GeminiProvider(api_key=limits.gemini.api_key, model=limits.gemini.model, client=http_client)
        if limits.gemini
        else None,
        cloudflare=(
            CloudflareProvider(
                api_token=limits.cloudflare.api_token,
                account_id=limits.cloudflare.account_id,
                model=limits.cloudflare.model,
                client=http_client,
            )
            if limits.cloudflare
            else None
        ),
        max_input_tokens=limits.max_batch_tokens + limits.other_changes_tokens + limits.prompt_reserve_tokens,
        max_output_tokens=limits.max_output_tokens,
    )
