from __future__ import annotations

from enum import StrEnum
from typing import Literal
from uuid import UUID

from pydantic import ConfigDict, Field

from .common import (
    AgentKind,
    CamelModel,
    ChangedFile,
    ChangeType,
    Confidence,
    Finding,
    Language,
    Severity,
    SkippedFile,
)


class AgentReviewOptions(CamelModel):
    model_config = ConfigDict(
        alias_generator=CamelModel.model_config["alias_generator"],
        populate_by_name=True,
        use_enum_values=True,
        extra="allow",
    )

    deadline_ms: int | None = Field(default=None, ge=0)
    llm_provider: Literal["groq", "gemini"] | None = None


class OtherChange(CamelModel):
    path: str
    change_type: ChangeType
    patch: str | None = None


class AgentReviewRequest(CamelModel):
    review_id: UUID
    language: Language | None = None
    files: list[ChangedFile] = Field(min_length=1, max_length=200)
    other_changes: list[OtherChange] | None = Field(default=None, max_length=200)
    confidence_threshold: Confidence | None = None
    options: AgentReviewOptions | None = None


class AgentLlmUsage(CamelModel):
    provider: str | None = None
    model: str | None = None
    fallback_depth: int | None = Field(default=None, ge=0)
    prompt_tokens: int | None = Field(default=None, ge=0)
    completion_tokens: int | None = Field(default=None, ge=0)


class AgentReviewResponse(CamelModel):
    review_id: UUID
    agent: AgentKind
    service_version: str | None = None
    findings: list[Finding]
    analyzed_file_count: int | None = Field(default=None, ge=0)
    skipped_files: list[SkippedFile] | None = None
    llm: AgentLlmUsage | None = None
    latency_ms: int | None = Field(default=None, ge=0)


class CapabilityRule(CamelModel):
    rule_id: str
    title: str | None = None
    default_severity: Severity


class Capabilities(CamelModel):
    agent: AgentKind
    version: str
    languages: list[Language]
    uses_llm: bool | None = None
    produces_deterministic_fixes: bool | None = None
    max_diff_bytes: int | None = Field(default=None, ge=0)
    max_file_tokens: int | None = Field(default=None, ge=0)
    rules: list[CapabilityRule] | None = None


class HealthStatus(StrEnum):
    OK = "ok"
    DEGRADED = "degraded"
    UNAVAILABLE = "unavailable"


class Health(CamelModel):
    status: HealthStatus
    version: str | None = None
    checks: dict[str, str] | None = None
