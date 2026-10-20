from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from uuid import UUID

from pydantic import AnyHttpUrl, Field

from .agent import HealthStatus
from .common import (
    AgentKind,
    AgentRunSummary,
    ApiError,
    CamelModel,
    ChangedFile,
    CombinedReport,
    Confidence,
    SkippedFile,
)


class ReviewTrigger(StrEnum):
    GITHUB_PULL_REQUEST = "github_pull_request"
    DASHBOARD_MANUAL = "dashboard_manual"


class ReviewJobPullRequest(CamelModel):
    number: int | None = None
    title: str | None = None
    head_ref: str | None = None
    base_ref: str | None = None


class ReviewJobRequest(CamelModel):
    repository_id: UUID
    organization_id: UUID
    trigger: ReviewTrigger
    triggered_by_user_id: UUID | None = None
    pull_request: ReviewJobPullRequest | None = None
    head_sha: str
    base_sha: str | None = None
    files: list[ChangedFile] = Field(min_length=1)
    skipped_files: list[SkippedFile] | None = None
    enabled_agents: list[AgentKind] | None = None
    confidence_threshold: Confidence | None = None
    agent_timeout_ms: int = Field(default=20000, ge=1000, le=120000)
    include_similar_past_issues: bool = True
    callback_url: AnyHttpUrl | None = None


class ReviewJobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    PARTIAL = "partial"
    FAILED = "failed"
    CANCELLED = "cancelled"


class ReviewJob(CamelModel):
    job_id: UUID
    review_id: UUID
    status: ReviewJobStatus
    created_at: datetime
    started_at: datetime | None = None
    completed_at: datetime | None = None
    agent_runs: list[AgentRunSummary] | None = None
    report: CombinedReport | None = None
    error: ApiError | None = None


class AgentHealthEntry(CamelModel):
    agent: AgentKind
    status: HealthStatus
    asleep: bool | None = None
    latency_ms: int | None = Field(default=None, ge=0)
    version: str | None = None


class AgentHealthSnapshot(CamelModel):
    checked_at: datetime
    agents: list[AgentHealthEntry]
