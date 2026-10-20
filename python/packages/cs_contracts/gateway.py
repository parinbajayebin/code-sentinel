from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any, Literal
from uuid import UUID

from pydantic import AnyHttpUrl, Field, field_validator

from .common import (
    AgentKind,
    CamelModel,
    CombinedReport,
    Confidence,
    PageInfo,
    RejectionReason,
    ReviewStatus,
    ReviewSummary,
)
from .orchestrator import ReviewTrigger


class WebhookAction(StrEnum):
    REVIEW_STARTED = "review_started"
    DUPLICATE_IGNORED = "duplicate_ignored"
    EVENT_IGNORED = "event_ignored"
    REPOSITORY_DISABLED = "repository_disabled"
    INSTALLATION_SYNCED = "installation_synced"
    BRANCH_IGNORED = "branch_ignored"
    FIXES_APPLYING = "fixes_applying"


class WebhookAccepted(CamelModel):
    accepted: bool
    review_id: UUID | None = None
    action: WebhookAction | None = None


class PullRequestReviewRequest(CamelModel):
    repository_id: UUID
    pull_request_number: int = Field(gt=0)


class ReviewAccepted(CamelModel):
    review_id: UUID
    status: Literal["queued", "running"]
    poll_url: AnyHttpUrl | None = None
    events_url: AnyHttpUrl | None = None


class CheckConclusion(StrEnum):
    PASS = "pass"
    FAIL = "fail"
    NEUTRAL = "neutral"


class AgentResult(StrEnum):
    CRITICAL = "critical"
    WARNING = "warning"
    INFO = "info"
    CLEAN = "clean"
    NOT_RUN = "not_run"
    RUNNING = "running"


class AgentResultEntry(CamelModel):
    agent: AgentKind
    result: AgentResult


class ReviewListItem(CamelModel):
    review_id: UUID
    repository_id: UUID | None = None
    repository_full_name: str
    trigger: ReviewTrigger | None = None
    pull_request_number: int | None = None
    pull_request_title: str | None = None
    head_sha: str | None = None
    status: ReviewStatus
    check_conclusion: CheckConclusion | None = None
    summary: ReviewSummary
    agent_results: list[AgentResultEntry] | None = None
    duration_ms: int | None = Field(default=None, ge=0)
    created_at: datetime


class ReviewDetail(CombinedReport):
    repository_id: UUID
    repository_full_name: str
    trigger: ReviewTrigger
    pull_request_title: str | None = None
    head_ref: str | None = None
    base_ref: str | None = None
    check_conclusion: CheckConclusion | None = None
    agent_results: list[AgentResultEntry]
    created_at: datetime
    started_at: datetime | None = None


class ReviewListResponse(CamelModel):
    items: list[ReviewListItem]
    page_info: PageInfo


class RejectSuggestionRequest(CamelModel):
    reason: RejectionReason | None = None
    comment: str | None = Field(default=None, max_length=1000)


class SuggestionDecision(CamelModel):
    finding_id: UUID
    suggestion_id: UUID
    state: Literal["accepted", "rejected"]
    commit_sha: str | None = None
    resolved_at: datetime | None = None


class ApplyAllFixesResult(CamelModel):
    review_id: UUID
    commit_sha: str
    applied: int = Field(ge=1)
    ai_applied: int = Field(ge=0)
    skipped: int = Field(ge=0)


class Repository(CamelModel):
    repository_id: UUID
    full_name: str
    default_branch: str | None = None
    primary_language: str | None = None
    is_private: bool | None = None
    review_enabled: bool
    last_review_at: datetime | None = None


class RepositoryListResponse(CamelModel):
    items: list[Repository]


class PullRequestListItem(CamelModel):
    number: int = Field(gt=0)
    title: str
    author: str | None = None
    head_sha: str
    head_ref: str
    base_ref: str
    draft: bool
    updated_at: datetime
    html_url: AnyHttpUrl
    reviewable: bool
    latest_review: ReviewListItem | None = None


class PullRequestListResponse(CamelModel):
    items: list[PullRequestListItem]


class BranchListResponse(CamelModel):
    items: list[str]
    truncated: bool


class Installation(CamelModel):
    organization_id: UUID
    account_login: str
    account_type: Literal["user", "organization"]
    suspended: bool
    repository_count: int = Field(ge=0)


class InstallationSummary(CamelModel):
    organization_id: UUID
    account_login: str
    account_type: Literal["user", "organization"]
    repository_count: int = Field(ge=0)


class InstallationListResponse(CamelModel):
    items: list[Installation]


class GithubLinkRequest(CamelModel):
    code: str = Field(min_length=1, max_length=200)


class GithubLinkResult(CamelModel):
    github_login: str
    installations: list[InstallationSummary]


class AgentMode(StrEnum):
    OFF = "off"
    COMMENT = "comment"
    BLOCK = "block"


class AgentModeSource(StrEnum):
    REPOSITORY = "repository"
    ORGANIZATION_DEFAULT = "organization_default"
    PLATFORM_DEFAULT = "platform_default"


class AgentSetting(CamelModel):
    agent: AgentKind
    mode: AgentMode
    source: AgentModeSource


class AgentModeUpdate(CamelModel):
    agent: AgentKind
    mode: AgentMode


def validate_branch_pattern(pattern: str) -> str:
    if not (1 <= len(pattern) <= 100):
        raise ValueError("Branch pattern length must be 1..100")
    if any(ch.isspace() for ch in pattern):
        raise ValueError("Branch patterns cannot contain spaces")
    if ".." in pattern:
        raise ValueError("Branch patterns cannot contain '..'")
    return pattern


class ThresholdSource(StrEnum):
    REPOSITORY_OVERRIDE = "repository_override"
    ORGANIZATION_DEFAULT = "organization_default"
    PLATFORM_DEFAULT = "platform_default"


class RepositoryConfig(CamelModel):
    repository_id: UUID
    full_name: str
    default_branch: str
    review_enabled: bool
    use_org_defaults: bool
    agents: list[AgentSetting]
    review_branches: list[str] = Field(max_length=20)
    effective_review_branches: list[str] = Field(min_length=1)
    confidence_threshold_override: Confidence | None = None
    effective_confidence_threshold: Confidence
    threshold_source: ThresholdSource
    agent_timeout_ms: int | None = None
    auto_fix_style: bool | None = None
    post_inline_comments: bool | None = None
    updated_at: datetime | None = None
    updated_by: str | None = None


DEFAULT_MFA_STEP_UP_MINUTES = 10


def is_step_up_fresh(
    claims: dict[str, Any],
    now_ms: float,
    minutes: int = DEFAULT_MFA_STEP_UP_MINUTES,
) -> bool:
    if claims.get("aal") != "aal2":
        return False
    amr = claims.get("amr") or []
    for entry in amr:
        if isinstance(entry, dict) and entry.get("method") == "totp":
            ts = entry.get("timestamp")
            if isinstance(ts, (int, float)):
                return (now_ms - float(ts) * 1000.0) <= minutes * 60_000.0
    return False


class RepositoryConfigUpdate(CamelModel):
    review_enabled: bool | None = None
    use_org_defaults: bool | None = None
    agents: list[AgentModeUpdate] | None = Field(default=None, min_length=1)
    review_branches: list[str] | None = Field(default=None, max_length=20)
    confidence_threshold_override: Confidence | None = None
    agent_timeout_ms: int | None = Field(default=None, ge=1000, le=120000)
    auto_fix_style: bool | None = None
    post_inline_comments: bool | None = None

    @field_validator("agents")
    @classmethod
    def _unique_agents(cls, value: list[AgentModeUpdate] | None) -> list[AgentModeUpdate] | None:
        if value is not None and len({item.agent for item in value}) != len(value):
            raise ValueError("Each agent may appear once")
        return value

    @field_validator("review_branches")
    @classmethod
    def _valid_branches(cls, value: list[str] | None) -> list[str] | None:
        if value is not None:
            return [validate_branch_pattern(p) for p in value]
        return value


class ReviewDefaults(CamelModel):
    organization_id: UUID
    agents: list[AgentSetting]
    confidence_threshold: Confidence


class ReviewDefaultsUpdate(CamelModel):
    agents: list[AgentModeUpdate] | None = Field(default=None, min_length=1)
    confidence_threshold: Confidence | None = None

    @field_validator("agents")
    @classmethod
    def _unique_agents(cls, value: list[AgentModeUpdate] | None) -> list[AgentModeUpdate] | None:
        if value is not None and len({item.agent for item in value}) != len(value):
            raise ValueError("Each agent may appear once")
        return value


class OrgRole(StrEnum):
    ADMIN = "admin"
    MEMBER = "member"


class OrganizationMembership(CamelModel):
    organization_id: UUID
    display_name: str
    role: OrgRole


class CurrentUser(CamelModel):
    user_id: UUID
    github_login: str | None = None
    email: str | None = None
    name: str | None = None
    avatar_url: str | None = None
    providers: list[str] | None = None
    organizations: list[OrganizationMembership]


class Session(CamelModel):
    session_id: UUID
    created_at: datetime
    last_active_at: datetime | None = None
    user_agent: str | None = None
    ip: str | None = None
    current: bool


class SessionList(CamelModel):
    items: list[Session]


class AgentHealthViewStatus(StrEnum):
    OK = "ok"
    DEGRADED = "degraded"
    ASLEEP = "asleep"
    UNAVAILABLE = "unavailable"
    UNKNOWN = "unknown"


class AgentsHealthItem(CamelModel):
    agent: AgentKind
    status: AgentHealthViewStatus
    latency_ms: int | None = Field(default=None, ge=0)


class AgentsHealth(CamelModel):
    checked_at: datetime | None = None
    agents: list[AgentsHealthItem]


class AuditAction(StrEnum):
    REPOSITORY_CONFIG_UPDATED = "repository_config_updated"
    REVIEW_DEFAULTS_UPDATED = "review_defaults_updated"
    REPOSITORY_REVIEWS_TOGGLED = "repository_reviews_toggled"
    FIX_ACCEPTED = "fix_accepted"
    FIX_REJECTED = "fix_rejected"
    FIXES_APPLIED = "fixes_applied"
    REVIEW_RERUN = "review_rerun"
    GITHUB_LINKED = "github_linked"
    INSTALLATIONS_SYNCED = "installations_synced"
    SESSION_REVOKED = "session_revoked"
    STEP_UP_REFUSED = "step_up_refused"


class AuditTargetType(StrEnum):
    REPOSITORY = "repository"
    ORGANIZATION = "organization"
    SUGGESTION = "suggestion"
    REVIEW = "review"
    SESSION = "session"
    INSTALLATION = "installation"
    USER = "user"


class AuditEvent(CamelModel):
    event_id: UUID
    action: AuditAction
    user_id: UUID | None = None
    actor: str | None = None
    target_type: AuditTargetType | None = None
    target_id: str | None = None
    ip: str | None = None
    user_agent: str | None = None
    metadata: dict[str, Any] | None = None
    created_at: datetime


class AuditEventList(CamelModel):
    items: list[AuditEvent]
    next_before: datetime | None = None


class GatewayHealth(CamelModel):
    status: Literal["ok", "degraded", "unavailable"] | None = None
    version: str | None = None
    dependencies: dict[str, str] | None = None
