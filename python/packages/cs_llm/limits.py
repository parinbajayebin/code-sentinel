from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass

from .quota_budget import QuotaLimits


@dataclass(frozen=True)
class ProviderSettings:
    api_key: str
    model: str
    limits: QuotaLimits


@dataclass(frozen=True)
class CloudflareSettings:
    api_token: str
    account_id: str
    model: str


@dataclass(frozen=True)
class LlmLimits:
    headroom: float
    max_output_tokens: int
    max_file_tokens: int
    max_batch_tokens: int
    review_max_tokens: int
    other_changes_tokens: int
    prompt_reserve_tokens: int
    groq: ProviderSettings | None = None
    gemini: ProviderSettings | None = None
    embedding: ProviderSettings | None = None
    cloudflare: CloudflareSettings | None = None


class LlmConfigError(Exception):
    def __init__(self, problems: list[str]) -> None:
        super().__init__(f"Invalid LLM configuration: {'; '.join(problems)}")
        self.problems = problems


def _blank_none(val: str | None) -> str | None:
    if val is None or val.strip() == "":
        return None
    return val.strip()


def _parse_pos_int(
    env: Mapping[str, str | None], key: str, default: int | None, problems: list[str]
) -> int | None:
    raw = _blank_none(env.get(key))
    if raw is None:
        return default
    try:
        num = int(raw)
    except ValueError:
        problems.append(f"{key} must be an integer")
        return default
    if num <= 0:
        problems.append(f"{key} must be positive")
        return default
    return num


def _parse_str(env: Mapping[str, str | None], key: str, default: str) -> str:
    return _blank_none(env.get(key)) or default


def load_llm_limits(env: Mapping[str, str | None] | None = None) -> LlmLimits:
    source = env if env is not None else os.environ
    problems: list[str] = []

    groq_key = _blank_none(source.get("GROQ_API_KEY"))
    groq_model = _parse_str(source, "GROQ_MODEL", "openai/gpt-oss-120b")
    groq_rpm = _parse_pos_int(source, "GROQ_RPM", 30, problems) or 30
    groq_tpm = _parse_pos_int(source, "GROQ_TPM", 8000, problems) or 8000
    groq_rpd = _parse_pos_int(source, "GROQ_RPD", 1000, problems) or 1000
    groq_tpd = _parse_pos_int(source, "GROQ_TPD", 200000, problems) or 200000

    gemini_key = _blank_none(source.get("GEMINI_API_KEY"))
    gemini_model = _parse_str(source, "GEMINI_MODEL", "gemini-3.5-flash-lite")
    gemini_rpm = _parse_pos_int(source, "GEMINI_RPM", 15, problems) or 15
    gemini_tpm = _parse_pos_int(source, "GEMINI_TPM", 250000, problems) or 250000
    gemini_rpd = _parse_pos_int(source, "GEMINI_RPD", 500, problems) or 500
    embed_model = _parse_str(source, "GEMINI_EMBEDDING_MODEL", "gemini-embedding-2")
    embed_rpm = _parse_pos_int(source, "GEMINI_EMBED_RPM", None, problems)
    embed_tpm = _parse_pos_int(source, "GEMINI_EMBED_TPM", None, problems)
    embed_rpd = _parse_pos_int(source, "GEMINI_EMBED_RPD", None, problems)

    cf_token = _blank_none(source.get("CLOUDFLARE_API_TOKEN"))
    cf_account = _blank_none(source.get("CLOUDFLARE_ACCOUNT_ID"))
    cf_model = _parse_str(source, "CLOUDFLARE_MODEL", "@cf/openai/gpt-oss-120b")
    if bool(cf_token) != bool(cf_account):
        problems.append("CLOUDFLARE_API_TOKEN and CLOUDFLARE_ACCOUNT_ID must be set together")

    headroom = 0.8
    raw_headroom = _blank_none(source.get("LLM_QUOTA_HEADROOM"))
    if raw_headroom is not None:
        try:
            headroom = float(raw_headroom)
            if not (0.0 < headroom <= 1.0):
                problems.append("LLM_QUOTA_HEADROOM must be in (0, 1]")
        except ValueError:
            problems.append("LLM_QUOTA_HEADROOM must be a number")

    max_output = _parse_pos_int(source, "LLM_MAX_OUTPUT_TOKENS", 2000, problems) or 2000
    max_file = _parse_pos_int(source, "LLM_MAX_FILE_TOKENS", 12000, problems) or 12000
    max_batch = _parse_pos_int(source, "LLM_MAX_BATCH_TOKENS", 40000, problems) or 40000
    review_max = _parse_pos_int(source, "LLM_REVIEW_MAX_TOKENS", 80000, problems) or 80000
    other_changes = _parse_pos_int(source, "LLM_OTHER_CHANGES_TOKENS", 4000, problems) or 4000
    prompt_reserve = _parse_pos_int(source, "LLM_PROMPT_RESERVE_TOKENS", 1000, problems) or 1000

    if problems:
        raise LlmConfigError(problems)

    groq = (
        ProviderSettings(
            api_key=groq_key,
            model=groq_model,
            limits=QuotaLimits(groq_rpm, groq_tpm, groq_rpd, groq_tpd),
        )
        if groq_key
        else None
    )
    gemini = (
        ProviderSettings(
            api_key=gemini_key,
            model=gemini_model,
            limits=QuotaLimits(gemini_rpm, gemini_tpm, gemini_rpd),
        )
        if gemini_key
        else None
    )
    embedding = (
        ProviderSettings(
            api_key=gemini_key,
            model=embed_model,
            limits=QuotaLimits(embed_rpm, embed_tpm, embed_rpd),
        )
        if (gemini_key and embed_rpm and embed_tpm and embed_rpd)
        else None
    )
    cloudflare = (
        CloudflareSettings(api_token=cf_token, account_id=cf_account, model=cf_model)
        if (cf_token and cf_account)
        else None
    )
    return LlmLimits(
        headroom=headroom,
        max_output_tokens=max_output,
        max_file_tokens=max_file,
        max_batch_tokens=max_batch,
        review_max_tokens=review_max,
        other_changes_tokens=other_changes,
        prompt_reserve_tokens=prompt_reserve,
        groq=groq,
        gemini=gemini,
        embedding=embedding,
        cloudflare=cloudflare,
    )
