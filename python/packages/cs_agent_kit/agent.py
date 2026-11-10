from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Protocol
from uuid import UUID

from cs_contracts import (
    AgentKind,
    AgentLlmUsage,
    AgentReviewOptions,
    CapabilityRule,
    ChangedFile,
    Finding,
    HealthStatus,
    Language,
    OtherChange,
    SkippedFile,
)
from cs_llm import LlmClient, LlmProviderName
from cs_service_kit import Logger


@dataclass(frozen=True)
class AgentLlmHandle:
    client: LlmClient
    provider: LlmProviderName


@dataclass
class AgentContext:
    review_id: UUID
    request_id: str
    logger: Logger
    deadline_at_ms: float | None
    other_changes: list[OtherChange] = field(default_factory=list)
    options: AgentReviewOptions = field(default_factory=AgentReviewOptions)
    llm: AgentLlmHandle | None = None
    aborted: bool = False

    def is_expired(self, now_ms: float) -> bool:
        return self.aborted or (self.deadline_at_ms is not None and now_ms >= self.deadline_at_ms)


@dataclass
class AnalysisResult:
    findings: list[Finding]
    skipped: list[SkippedFile] = field(default_factory=list)
    llm: AgentLlmUsage | None = None


class ReviewAgent(Protocol):
    kind: AgentKind
    version: str
    languages: list[Language]
    uses_llm: bool
    produces_deterministic_fixes: bool
    max_diff_bytes: int
    max_file_tokens: int
    rules: list[CapabilityRule] | None

    async def analyze(self, files: list[ChangedFile], context: AgentContext) -> AnalysisResult: ...


HealthCheckFn = Callable[[], Awaitable[dict[str, HealthStatus]]]
