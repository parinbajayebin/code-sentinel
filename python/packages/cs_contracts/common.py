from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel


class CamelModel(BaseModel):
    """Base Pydantic model supporting snake_case in Python and camelCase on JSON wire."""

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        use_enum_values=True,
    )

    def to_wire(self) -> dict[str, Any]:
        return self.model_dump(by_alias=True, exclude_none=True, mode="json")


class AgentKind(StrEnum):
    SECURITY = "security"
    STYLE = "style"
    PERFORMANCE = "performance"
    LOGIC = "logic"
    DOCUMENTATION = "documentation"


ALL_AGENTS: tuple[AgentKind, ...] = (
    AgentKind.SECURITY,
    AgentKind.STYLE,
    AgentKind.PERFORMANCE,
    AgentKind.LOGIC,
    AgentKind.DOCUMENTATION,
)


class Severity(StrEnum):
    CRITICAL = "critical"
    WARNING = "warning"
    INFO = "info"


Confidence = Annotated[float, Field(ge=0.0, le=1.0)]


class Language(StrEnum):
    JAVASCRIPT = "javascript"
    TYPESCRIPT = "typescript"
    PYTHON = "python"
    UNKNOWN = "unknown"


class CodeLocation(CamelModel):
    file_path: str
    line_start: int = Field(ge=1)
    line_end: int = Field(ge=1)


class ChangeType(StrEnum):
    ADDED = "added"
    MODIFIED = "modified"
    RENAMED = "renamed"
    DELETED = "deleted"


class ChangedFile(CamelModel):
    path: str
    language: Language
    change_type: ChangeType = ChangeType.MODIFIED
    previous_path: str | None = None
    patch: str
    content: str | None = None


class SkipReason(StrEnum):
    UNSUPPORTED_LANGUAGE = "unsupported_language"
    TOO_LARGE = "too_large"
    GENERATED_FILE = "generated_file"
    BINARY = "binary"
    OVER_BUDGET = "over_budget"


class SkippedFile(CamelModel):
    path: str
    reason: SkipReason


class ReportSkippedFile(SkippedFile):
    agents: list[AgentKind] | None = None


class ReviewCoverage(CamelModel):
    files_total: int = Field(ge=0)
    files_reviewed: int = Field(ge=0)
    changed_lines_total: int = Field(ge=0)
    changed_lines_reviewed: int = Field(ge=0)


class SuggestionKind(StrEnum):
    DETERMINISTIC = "deterministic"
    AI_SUGGESTED = "ai_suggested"


class SuggestionState(StrEnum):
    PROPOSED = "proposed"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    SUPERSEDED = "superseded"


class RejectionReason(StrEnum):
    FALSE_POSITIVE = "false_positive"
    NOT_APPLICABLE = "not_applicable"
    WILL_FIX_MANUALLY = "will_fix_manually"
    OTHER = "other"


class Suggestion(CamelModel):
    id: UUID | None = None
    kind: SuggestionKind
    state: SuggestionState | None = None
    original_snippet: str
    suggested_snippet: str
    explanation: str | None = None
    commit_sha: str | None = None
    rejection_reason: RejectionReason | None = None


class SimilarPastIssue(CamelModel):
    finding_id: UUID
    similarity_score: float = Field(ge=0.0, le=1.0)
    title: str
    repository_full_name: str | None = None
    review_id: UUID | None = None
    pull_request_number: int | None = Field(default=None, gt=0)
    resolution: str | None = None
    occurred_at: datetime | None = None


class AlsoReported(CamelModel):
    agent: AgentKind
    rule_id: str
    title: str
    description: str
    severity: Severity
    confidence: Confidence


class Finding(CamelModel):
    id: UUID | None = None
    agent: AgentKind
    rule_id: str
    title: str
    description: str
    location: CodeLocation
    severity: Severity
    confidence: Confidence
    cwe_id: str | None = None
    suggestion: Suggestion | None = None
    similar_past_issues: list[SimilarPastIssue] | None = None
    duplicate_count: int | None = Field(default=None, ge=1)
    also_reported_by: list[AlsoReported] | None = None


class AgentRunStatus(StrEnum):
    SUCCEEDED = "succeeded"
    TIMED_OUT = "timed_out"
    FAILED = "failed"
    SKIPPED = "skipped"


class AgentRunSummary(CamelModel):
    agent: AgentKind
    status: AgentRunStatus
    findings_count: int | None = Field(default=None, ge=0)
    latency_ms: int | None = Field(default=None, ge=0)
    llm_provider: str | None = None
    error_code: str | None = None


class ReviewSummary(CamelModel):
    critical_count: int = Field(ge=0)
    warning_count: int = Field(ge=0)
    info_count: int = Field(ge=0)
    auto_fixed_count: int = Field(ge=0)
    suggested_fix_count: int = Field(ge=0)


class ReviewStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    PARTIAL = "partial"
    FAILED = "failed"


class CombinedReport(CamelModel):
    review_id: UUID
    status: ReviewStatus
    repository_full_name: str | None = None
    pull_request_number: int | None = None
    head_sha: str | None = None
    confidence_threshold: Confidence | None = None
    summary: ReviewSummary
    findings: list[Finding]
    agent_runs: list[AgentRunSummary]
    skipped_files: list[ReportSkippedFile] | None = None
    coverage: ReviewCoverage | None = None
    duration_ms: int | None = Field(default=None, ge=0)
    completed_at: datetime | None = None


class ApiError(CamelModel):
    code: str
    message: str
    details: dict[str, Any] | None = None
    request_id: str | None = None


class PageInfo(CamelModel):
    total: int = Field(ge=0)
    limit: int = Field(ge=0)
    offset: int = Field(ge=0)
