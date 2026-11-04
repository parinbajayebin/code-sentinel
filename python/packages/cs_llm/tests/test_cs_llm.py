from __future__ import annotations

import json

import httpx
import pytest

from cs_llm import (
    GeminiEmbedder,
    GeminiProvider,
    GroqProvider,
    InputTooLargeError,
    LlmClient,
    LlmConfigError,
    LlmRequest,
    QuotaBudget,
    QuotaCost,
    QuotaLimits,
    ReserveBlocked,
    ReserveOk,
    estimate_tokens,
    load_llm_limits,
)


def test_estimate_tokens_and_limits() -> None:
    assert estimate_tokens("abcdef") == 2
    limits = load_llm_limits({"GROQ_API_KEY": "gsk_123", "GEMINI_API_KEY": "AIza_123"})
    assert limits.groq is not None
    assert limits.groq.limits.tokens_per_minute == 8000
    assert limits.gemini is not None
    with pytest.raises(LlmConfigError):
        load_llm_limits({"CLOUDFLARE_API_TOKEN": "tok"})


def test_quota_budget_sliding_window() -> None:
    now = 1_000_000.0
    budget = QuotaBudget(
        QuotaLimits(requests_per_minute=2, tokens_per_minute=100, requests_per_day=10, tokens_per_day=500),
        headroom=1.0,
        now_ms=lambda: now,
    )
    r1 = budget.try_reserve(QuotaCost(requests=1, tokens=60))
    assert isinstance(r1, ReserveOk)
    r2 = budget.try_reserve(QuotaCost(requests=1, tokens=60))
    assert isinstance(r2, ReserveBlocked)
    assert r2.retry_at_ms is not None and r2.retry_at_ms > now

    budget.settle(r1.reservation, 30)
    r3 = budget.try_reserve(QuotaCost(requests=1, tokens=60))
    assert isinstance(r3, ReserveOk)

    now += 61_000.0
    assert budget.remaining_share() == 0.8
    now += 86_400_000.0
    assert budget.remaining_share() == 1.0


@pytest.mark.asyncio
async def test_llm_client_groq_to_gemini_fallback() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if "groq.com" in str(request.url):
            return httpx.Response(429, headers={"retry-after": "5"}, json={"error": "rate limit"})
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {"content": {"parts": [{"text": '{"findings": []}'}]}, "finishReason": "STOP"}
                ],
                "usageMetadata": {"promptTokenCount": 12, "candidatesTokenCount": 4},
                "modelVersion": "gemini-3.5-flash-lite",
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = LlmClient(
            groq=GroqProvider(api_key="gsk", model="openai/gpt-oss-120b", client=http),
            gemini=GeminiProvider(api_key="AIza", model="gemini-3.5-flash-lite", client=http),
            max_input_tokens=500,
            max_output_tokens=200,
        )
        res = await client.complete(
            LlmRequest(
                system_prompt="sys", prompt="usr", schema_name="test", response_schema={"type": "object"}
            ),
            provider="groq",
        )
        assert res.provider == "gemini"
        assert res.fallback_depth == 1
        assert res.prompt_tokens == 12

        with pytest.raises(InputTooLargeError):
            await client.complete(
                LlmRequest(
                    system_prompt="a" * 2000, prompt="b", schema_name="t", response_schema={"type": "object"}
                ),
                provider="groq",
            )


@pytest.mark.asyncio
async def test_gemini_embedder() -> None:
    vec = [0.1] * 768

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        assert payload["outputDimensionality"] == 768
        return httpx.Response(
            200, json={"embedding": {"values": vec}, "usageMetadata": {"promptTokenCount": 5}}
        )

    budget = QuotaBudget(QuotaLimits(10, 1000, 100), headroom=1.0)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        embedder = GeminiEmbedder(api_key="AIza", model="gemini-embedding-2", budget=budget, client=http)
        out = await embedder.embed_many(["sql injection"])
        assert len(out) == 1
        assert len(out[0]) == 768
