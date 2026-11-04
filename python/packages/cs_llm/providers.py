from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import quote

import httpx

from .errors import LlmBackendName, LlmProviderError, LlmQuotaError

GROQ_BASE_URL = "https://api.groq.com/openai/v1"
GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
CLOUDFLARE_BASE_URL = "https://api.cloudflare.com/client/v4"
RETRY_DELAY_RE = re.compile(r"^(\d+(?:\.\d+)?)s$")


@dataclass(frozen=True)
class ProviderRequest:
    system_prompt: str
    prompt: str
    schema_name: str
    response_schema: dict[str, Any]
    max_output_tokens: int
    temperature: float = 0.0


@dataclass(frozen=True)
class ProviderResponse:
    text: str
    provider: LlmBackendName
    model: str
    prompt_tokens: int
    completion_tokens: int


class LlmProvider(Protocol):
    name: LlmBackendName
    model: str

    async def complete(
        self, request: ProviderRequest, *, timeout_s: float | None = None
    ) -> ProviderResponse: ...


def _http_error(provider: LlmBackendName, status: int, retry_after_ms: int | None) -> LlmProviderError:
    if status == 429:
        return LlmQuotaError(
            f"{provider} rate limited (429)", provider=provider, status=429, retry_after_ms=retry_after_ms
        )
    return LlmProviderError(f"{provider} HTTP {status}", provider=provider, kind="http", status=status)


def _retry_after_ms(header: str | None) -> int | None:
    if header is None:
        return None
    try:
        secs = float(header)
        if math.isfinite(secs) and secs >= 0:
            return math.ceil(secs * 1000)
    except ValueError:
        return None
    return None


def _gemini_retry_delay_ms(body: Any) -> int | None:
    if not isinstance(body, dict):
        return None
    err = body.get("error")
    if not isinstance(err, dict):
        return None
    for detail in err.get("details") or []:
        if isinstance(detail, dict) and isinstance(detail.get("retryDelay"), str):
            m = RETRY_DELAY_RE.match(detail["retryDelay"])
            if m:
                return math.ceil(float(m.group(1)) * 1000)
    return None


async def _post_json(
    client: httpx.AsyncClient,
    provider: LlmBackendName,
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    timeout_s: float | None,
) -> httpx.Response:
    try:
        return await client.post(url, headers=headers, json=payload, timeout=timeout_s)
    except httpx.TimeoutException as exc:
        raise LlmProviderError(f"{provider} request timed out", provider=provider, kind="timed_out") from exc
    except httpx.HTTPError as exc:
        raise LlmProviderError(f"{provider} network failure", provider=provider, kind="network") from exc


class _OpenAIChatProvider:
    def __init__(
        self,
        *,
        name: LlmBackendName,
        url: str,
        api_key: str,
        model: str,
        extra: dict[str, Any] | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.name = name
        self.model = model
        self._url = url
        self._api_key = api_key
        self._extra = extra or {}
        self._client = client

    async def complete(self, request: ProviderRequest, *, timeout_s: float | None = None) -> ProviderResponse:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": request.system_prompt},
                {"role": "user", "content": request.prompt},
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": request.schema_name,
                    "strict": True,
                    "schema": request.response_schema,
                },
            },
            "max_completion_tokens": request.max_output_tokens,
            "temperature": request.temperature,
            "reasoning_effort": "low",
            **self._extra,
        }
        if self._client is not None:
            resp = await _post_json(
                self._client,
                self.name,
                self._url,
                {"Authorization": f"Bearer {self._api_key}"},
                payload,
                timeout_s,
            )
        else:
            async with httpx.AsyncClient() as c:
                resp = await _post_json(
                    c, self.name, self._url, {"Authorization": f"Bearer {self._api_key}"}, payload, timeout_s
                )

        if resp.status_code < 200 or resp.status_code >= 300:
            raise _http_error(self.name, resp.status_code, _retry_after_ms(resp.headers.get("retry-after")))

        try:
            body = resp.json()
            choices = body["choices"]
            choice = choices[0]
            usage = body["usage"]
            prompt_tokens = int(usage["prompt_tokens"])
            completion_tokens = int(usage["completion_tokens"])
        except Exception as exc:
            raise LlmProviderError(
                f"{self.name} unexpected completion shape", provider=self.name, kind="invalid_response"
            ) from exc

        if choice.get("finish_reason") == "length":
            raise LlmProviderError(
                f"{self.name} output hit max_completion_tokens", provider=self.name, kind="invalid_response"
            )
        content = (choice.get("message") or {}).get("content")
        if not isinstance(content, str) or not content:
            raise LlmProviderError(f"{self.name} empty content", provider=self.name, kind="invalid_response")

        return ProviderResponse(
            text=content,
            provider=self.name,
            model=str(body.get("model") or self.model),
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )


class GroqProvider(_OpenAIChatProvider):
    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        base_url: str = GROQ_BASE_URL,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        super().__init__(
            name="groq",
            url=f"{base_url.rstrip('/')}/chat/completions",
            api_key=api_key,
            model=model,
            extra={"include_reasoning": False},
            client=client,
        )


class CloudflareProvider(_OpenAIChatProvider):
    def __init__(
        self,
        *,
        api_token: str,
        account_id: str,
        model: str,
        base_url: str = CLOUDFLARE_BASE_URL,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        super().__init__(
            name="cloudflare",
            url=f"{base_url.rstrip('/')}/accounts/{quote(account_id, safe='')}/ai/v1/chat/completions",
            api_key=api_token,
            model=model,
            client=client,
        )


class GeminiProvider:
    name: LlmBackendName = "gemini"

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        base_url: str = GEMINI_BASE_URL,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.model = model
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._client = client

    async def complete(self, request: ProviderRequest, *, timeout_s: float | None = None) -> ProviderResponse:
        url = f"{self._base_url}/models/{quote(self.model, safe='')}:generateContent"
        payload = {
            "systemInstruction": {"parts": [{"text": request.system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": request.prompt}]}],
            "generationConfig": {
                "responseMimeType": "application/json",
                "responseJsonSchema": request.response_schema,
                "maxOutputTokens": request.max_output_tokens,
                "temperature": request.temperature,
            },
        }
        headers = {"x-goog-api-key": self._api_key}
        if self._client is not None:
            resp = await _post_json(self._client, self.name, url, headers, payload, timeout_s)
        else:
            async with httpx.AsyncClient() as c:
                resp = await _post_json(c, self.name, url, headers, payload, timeout_s)

        try:
            body = resp.json()
        except Exception:
            body = None

        if resp.status_code < 200 or resp.status_code >= 300:
            raise _http_error(self.name, resp.status_code, _gemini_retry_delay_ms(body))

        if not isinstance(body, dict):
            raise LlmProviderError(
                "gemini unexpected generateContent shape", provider=self.name, kind="invalid_response"
            )
        block_reason = (body.get("promptFeedback") or {}).get("blockReason")
        if block_reason:
            raise LlmProviderError(
                f"gemini prompt blocked ({block_reason})", provider=self.name, kind="invalid_response"
            )
        candidates = body.get("candidates") or []
        if not candidates:
            raise LlmProviderError("gemini no candidates", provider=self.name, kind="invalid_response")
        candidate = candidates[0]
        finish_reason = candidate.get("finishReason")
        if finish_reason and finish_reason != "STOP":
            raise LlmProviderError(
                f"gemini finishReason {finish_reason}", provider=self.name, kind="invalid_response"
            )
        parts = ((candidate.get("content") or {}).get("parts")) or []
        text = "".join(str(p.get("text") or "") for p in parts if isinstance(p, dict))
        if not text:
            raise LlmProviderError("gemini empty content", provider=self.name, kind="invalid_response")

        usage = body.get("usageMetadata") or {}
        prompt_tokens = int(usage.get("promptTokenCount") or 0)
        completion_tokens = int(usage.get("candidatesTokenCount") or 0) + int(
            usage.get("thoughtsTokenCount") or 0
        )
        return ProviderResponse(
            text=text,
            provider=self.name,
            model=str(body.get("modelVersion") or self.model),
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )
