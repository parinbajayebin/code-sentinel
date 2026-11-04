from __future__ import annotations

from typing import Literal

LlmProviderName = Literal["groq", "gemini"]
LlmBackendName = Literal["groq", "gemini", "cloudflare"]
LlmErrorKind = Literal["rate_limited", "http", "network", "timed_out", "aborted", "invalid_response"]


class LlmProviderError(Exception):
    def __init__(
        self,
        message: str,
        *,
        provider: LlmBackendName,
        kind: LlmErrorKind,
        status: int | None = None,
        retry_after_ms: int | None = None,
    ) -> None:
        super().__init__(message)
        self.provider = provider
        self.kind = kind
        self.status = status
        self.retry_after_ms = retry_after_ms


class LlmQuotaError(LlmProviderError):
    def __init__(
        self,
        message: str,
        *,
        provider: LlmBackendName,
        status: int | None = None,
        retry_after_ms: int | None = None,
    ) -> None:
        super().__init__(
            message,
            provider=provider,
            kind="rate_limited",
            status=status,
            retry_after_ms=retry_after_ms,
        )


class InputTooLargeError(Exception):
    def __init__(self, estimated_tokens: int, max_tokens: int) -> None:
        super().__init__(f"LLM input of ~{estimated_tokens} tokens exceeds the {max_tokens}-token limit")
        self.estimated_tokens = estimated_tokens
        self.max_tokens = max_tokens


class LlmUnavailableError(Exception):
    def __init__(self, provider: LlmProviderName) -> None:
        super().__init__(f"LLM provider {provider} is not configured")
        self.provider = provider
