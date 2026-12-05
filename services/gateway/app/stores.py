from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal, cast
from uuid import UUID, uuid4

from sqlalchemy import delete, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cs_contracts import (
    AgentKind,
    AgentMode,
    AgentRunSummary,
    AuditAction,
    AuditEvent,
    AuditTargetType,
    CheckConclusion,
    CombinedReport,
    OrgRole,
    RejectionReason,
    RepositoryConfigUpdate,
    ReviewDefaultsUpdate,
    ReviewJob,
    ReviewStatus,
    ReviewTrigger,
    SuggestionKind,
    SuggestionState,
)
from cs_db import (
    SEED_IDS,
    AuditEventRow,
    GithubInstallationRow,
    GithubUserTokenRow,
    OrganizationAgentDefaultRow,
    OrganizationMemberRow,
    OrganizationRow,
    RepositoryAgentConfigRow,
    RepositoryMemberRow,
    RepositoryRow,
    RepositorySettingRow,
    ReviewRow,
    SessionActivityRow,
    SuggestionRow,
    UserRow,
)

from .auth import RepositoryScope
from .effective_config import (
    EffectiveRepositoryConfig,
    OrganizationDefaultsInput,
    RepositoryConfigInputs,
    RepositorySettingsInput,
    resolve_effective_config,
)


@dataclass
class RepositoryRecord:
    repository_id: UUID
    organization_id: UUID
    github_installation_id: UUID
    github_repo_id: int
    full_name: str
    review_enabled: bool
    github_installation_number: int | None = None


@dataclass
class RepositorySummary:
    repository_id: UUID
    full_name: str
    default_branch: str
    is_private: bool
    review_enabled: bool
    primary_language: str | None = None


@dataclass
class InstallationAccount:
    github_id: int
    login: str
    type: Literal["user", "organization"]


@dataclass
class SyncedRepository:
    github_repo_id: int
    full_name: str
    default_branch: str
    is_private: bool
    primary_language: str | None = None


@dataclass
class InstallationSummary:
    installation_id: UUID
    organization_id: UUID
    github_installation_id: int
    account_login: str
    account_type: Literal["user", "organization"]
    suspended: bool
    repository_count: int


@dataclass
class SealedGithubTokens:
    access_token_sealed: str
    refresh_token_sealed: str | None = None
    expires_at: datetime | None = None
    refresh_expires_at: datetime | None = None


class GithubAccountTakenError(Exception):
    def __init__(self) -> None:
        super().__init__("This GitHub account is linked to another user")


@dataclass
class MembershipRecord:
    organization_id: UUID
    display_name: str
    role: OrgRole
    repository_ids: list[UUID] | None = None


@dataclass
class UserRecord:
    user_id: UUID
    memberships: list[MembershipRecord]
    github_user_id: int | None = None
    github_login: str | None = None
    email: str | None = None
    name: str | None = None
    avatar_url: str | None = None


@dataclass
class SessionRecord:
    session_id: UUID
    created_at: datetime
    last_active_at: datetime | None = None
    user_agent: str | None = None
    ip: str | None = None


@dataclass
class ReviewRecord:
    review_id: UUID
    organization_id: UUID
    repository_id: UUID
    repository_full_name: str
    trigger: ReviewTrigger
    head_sha: str
    status: Literal["queued", "running", "completed", "partial", "failed", "cancelled"]
    confidence_threshold: float
    created_at: datetime
    pr_number: int | None = None
    pr_title: str | None = None
    head_ref: str | None = None
    base_ref: str | None = None
    github_check_run_id: int | None = None
    check_conclusion: CheckConclusion | None = None
    duration_ms: int | None = None
    started_at: datetime | None = None
    report: CombinedReport | None = None
    agent_progress: list[AgentRunSummary] | None = None


@dataclass
class SuggestionRecord:
    suggestion_id: UUID
    finding_id: UUID
    review_id: UUID
    repository_id: UUID
    agent: AgentKind
    rule_id: str
    title: str
    file_path: str
    line_start: int
    line_end: int
    kind: SuggestionKind
    state: SuggestionState
    original_snippet: str
    suggested_snippet: str
    head_sha: str
    pr_number: int | None = None
    explanation: str | None = None
    github_comment_id: int | None = None
    resolution_commit_sha: str | None = None
    rejection_reason: RejectionReason | None = None


class InMemoryStores:
    """In-memory implementation of all gateway stores (dev seed and unit tests)."""

    def __init__(self) -> None:
        self.orgs: dict[UUID, dict[str, Any]] = {}
        self.org_defaults: dict[UUID, OrganizationDefaultsInput] = {}
        self.users_by_id: dict[UUID, UserRecord] = {}
        self.active_sessions: dict[UUID, SessionRecord] = {}
        self.session_user: dict[UUID, UUID] = {}
        self.totp_users: set[UUID] = set()
        self.github_tokens: dict[UUID, SealedGithubTokens] = {}
        self.installations_by_id: dict[UUID, InstallationSummary] = {}
        self.repos_by_id: dict[UUID, dict[str, Any]] = {}
        self.repo_settings: dict[UUID, RepositorySettingsInput] = {}
        self.repo_modes: dict[UUID, dict[AgentKind, AgentMode]] = {}
        self.repo_updated: dict[UUID, tuple[datetime, str]] = {}
        self.reviews_by_id: dict[UUID, ReviewRecord] = {}
        self.suggestions_by_id: dict[UUID, SuggestionRecord] = {}
        self.audit_events: list[tuple[UUID | None, AuditEvent]] = []

        # Sub-facades matching the store protocol interfaces
        self.repositories = self
        self.installations = self
        self.repository_config = self
        self.users = self
        self.sessions = self
        self.reviews = self
        self.suggestions = self
        self.audit = self

    # -- Sessions --
    async def is_active(self, session_id: UUID) -> bool:
        return session_id in self.active_sessions

    async def has_authenticator(self, user_id: UUID) -> bool:
        return user_id in self.totp_users

    async def touch(
        self, *, session_id: UUID, user_id: UUID, ip: str | None, user_agent: str | None, at_ms: float
    ) -> None:
        sess = self.active_sessions.get(session_id)
        if sess is None:
            return
        sess.last_active_at = datetime.fromtimestamp(at_ms / 1000.0, tz=UTC)
        if ip:
            sess.ip = ip
        if user_agent:
            sess.user_agent = user_agent

    async def list_for_user(self, user_id: UUID) -> list[SessionRecord]:
        return [sess for sid, sess in self.active_sessions.items() if self.session_user.get(sid) == user_id]

    async def revoke(self, user_id: UUID, session_id: UUID) -> bool:
        if self.session_user.get(session_id) != user_id:
            return False
        self.active_sessions.pop(session_id, None)
        self.session_user.pop(session_id, None)
        return True

    # -- Users --
    async def find_by_id(self, user_id: UUID) -> UserRecord | None:
        return self.users_by_id.get(user_id)

    async def find_by_github_id(self, github_user_id: int) -> UserRecord | None:
        return next((u for u in self.users_by_id.values() if u.github_user_id == github_user_id), None)

    async def record_sign_in(
        self, *, user_id: UUID, email: str | None, name: str | None, avatar_url: str | None, at_ms: float
    ) -> None:
        existing = self.users_by_id.get(user_id)
        if existing is None:
            self.users_by_id[user_id] = UserRecord(
                user_id=user_id, memberships=[], email=email, name=name, avatar_url=avatar_url
            )
            return
        if email is not None:
            existing.email = email
        if name is not None:
            existing.name = name
        if avatar_url is not None:
            existing.avatar_url = avatar_url

    async def link_github(self, user_id: UUID, *, github_user_id: int, login: str) -> None:
        owner = next(
            (
                u
                for u in self.users_by_id.values()
                if u.github_user_id == github_user_id and u.user_id != user_id
            ),
            None,
        )
        if owner is not None:
            raise GithubAccountTakenError()
        user = self.users_by_id.setdefault(user_id, UserRecord(user_id=user_id, memberships=[]))
        user.github_user_id = github_user_id
        user.github_login = login

    async def set_membership(
        self, *, user_id: UUID, organization_id: UUID, role: OrgRole, repository_ids: list[UUID] | None = None
    ) -> None:
        user = self.users_by_id.setdefault(user_id, UserRecord(user_id=user_id, memberships=[]))
        org = self.orgs.get(organization_id, {})
        disp = str(org.get("display_name") or org.get("login") or organization_id)
        user.memberships = [m for m in user.memberships if m.organization_id != organization_id]
        user.memberships.append(
            MembershipRecord(
                organization_id=organization_id,
                display_name=disp,
                role=role,
                repository_ids=repository_ids,
            )
        )

    # -- Installations & Repositories --
    async def upsert_installation(
        self,
        *,
        github_installation_id: int,
        account: InstallationAccount,
        suspended_at: datetime | None = None,
    ) -> tuple[UUID, UUID]:
        org_id = next(
            (oid for oid, o in self.orgs.items() if o["github_org_id"] == account.github_id),
            None,
        )
        if org_id is None:
            org_id = uuid4()
            self.orgs[org_id] = {
                "github_org_id": account.github_id,
                "login": account.login,
                "display_name": account.login,
                "account_type": account.type,
            }
            self.org_defaults[org_id] = OrganizationDefaultsInput(threshold=0.8, modes={})
        inst = next(
            (
                i
                for i in self.installations_by_id.values()
                if i.github_installation_id == github_installation_id
            ),
            None,
        )
        if inst is None:
            inst = InstallationSummary(
                installation_id=uuid4(),
                organization_id=org_id,
                github_installation_id=github_installation_id,
                account_login=account.login,
                account_type=account.type,
                suspended=suspended_at is not None,
                repository_count=0,
            )
            self.installations_by_id[inst.installation_id] = inst
        else:
            inst.suspended = suspended_at is not None
            inst.account_login = account.login
        return org_id, inst.installation_id

    async def set_suspended(self, github_installation_id: int, at: datetime | None) -> None:
        for inst in self.installations_by_id.values():
            if inst.github_installation_id == github_installation_id:
                inst.suspended = at is not None

    async def mark_uninstalled(self, github_installation_id: int, at: datetime) -> None:
        for inst in list(self.installations_by_id.values()):
            if inst.github_installation_id == github_installation_id:
                for repo in self.repos_by_id.values():
                    if repo["installation_id"] == inst.installation_id:
                        repo["removed_at"] = at
                self.installations_by_id.pop(inst.installation_id, None)

    async def sync_repositories(
        self, github_installation_id: int, repos: list[SyncedRepository], now: datetime
    ) -> None:
        inst = next(
            (
                i
                for i in self.installations_by_id.values()
                if i.github_installation_id == github_installation_id
            ),
            None,
        )
        if inst is None:
            return
        incoming_ids = {r.github_repo_id for r in repos}
        for r in self.repos_by_id.values():
            if r["installation_id"] == inst.installation_id and r["github_repo_id"] not in incoming_ids:
                r["removed_at"] = now
        for sr in repos:
            existing = next(
                (r for r in self.repos_by_id.values() if r["github_repo_id"] == sr.github_repo_id),
                None,
            )
            if existing is None:
                rid = uuid4()
                self.repos_by_id[rid] = {
                    "repository_id": rid,
                    "organization_id": inst.organization_id,
                    "installation_id": inst.installation_id,
                    "github_repo_id": sr.github_repo_id,
                    "full_name": sr.full_name,
                    "default_branch": sr.default_branch,
                    "primary_language": sr.primary_language,
                    "is_private": sr.is_private,
                    "review_enabled": True,
                    "use_org_defaults": True,
                    "removed_at": None,
                }
            else:
                existing["full_name"] = sr.full_name
                existing["default_branch"] = sr.default_branch
                existing["primary_language"] = sr.primary_language
                existing["is_private"] = sr.is_private
                existing["removed_at"] = None
        inst.repository_count = sum(
            1
            for r in self.repos_by_id.values()
            if r["installation_id"] == inst.installation_id and r["removed_at"] is None
        )

    async def list_installations_for_user(self, user_id: UUID) -> list[InstallationSummary]:
        user = self.users_by_id.get(user_id)
        if not user:
            return []
        org_ids = {m.organization_id for m in user.memberships}
        return [i for i in self.installations_by_id.values() if i.organization_id in org_ids]

    async def get_github_tokens(self, user_id: UUID) -> SealedGithubTokens | None:
        return self.github_tokens.get(user_id)

    async def save_github_tokens(self, user_id: UUID, tokens: SealedGithubTokens) -> None:
        self.github_tokens[user_id] = tokens

    async def find_by_github_repo_id(self, github_repo_id: int) -> RepositoryRecord | None:
        for r in self.repos_by_id.values():
            if r["github_repo_id"] == github_repo_id and r["removed_at"] is None:
                inst = self.installations_by_id.get(r["installation_id"])
                if inst is None or inst.suspended:
                    return None
                return RepositoryRecord(
                    repository_id=r["repository_id"],
                    organization_id=r["organization_id"],
                    github_installation_id=r["installation_id"],
                    github_installation_number=inst.github_installation_id,
                    github_repo_id=r["github_repo_id"],
                    full_name=r["full_name"],
                    review_enabled=r["review_enabled"],
                )
        return None

    async def find_for_organization(
        self, scope: RepositoryScope, repository_id: UUID
    ) -> RepositoryRecord | None:
        r = self.repos_by_id.get(repository_id)
        if r is None or r["removed_at"] is not None or r["organization_id"] != scope.organization_id:
            return None
        if scope.repository_ids is not None and repository_id not in scope.repository_ids:
            return None
        inst = self.installations_by_id.get(r["installation_id"])
        if inst is None or inst.suspended:
            return None
        return RepositoryRecord(
            repository_id=r["repository_id"],
            organization_id=r["organization_id"],
            github_installation_id=r["installation_id"],
            github_installation_number=inst.github_installation_id,
            github_repo_id=r["github_repo_id"],
            full_name=r["full_name"],
            review_enabled=r["review_enabled"],
        )

    async def list_for_organization(self, scope: RepositoryScope) -> list[RepositorySummary]:
        items = [
            RepositorySummary(
                repository_id=r["repository_id"],
                full_name=r["full_name"],
                default_branch=r["default_branch"],
                is_private=r["is_private"],
                primary_language=r["primary_language"],
                review_enabled=r["review_enabled"],
            )
            for r in self.repos_by_id.values()
            if r["removed_at"] is None
            and r["organization_id"] == scope.organization_id
            and (scope.repository_ids is None or r["repository_id"] in scope.repository_ids)
        ]
        items.sort(key=lambda item: item.full_name)
        return items

    # -- Repository Config & Org Defaults --
    async def get_config_inputs(self, repository_id: UUID) -> RepositoryConfigInputs | None:
        r = self.repos_by_id.get(repository_id)
        if r is None or r["removed_at"] is not None:
            return None
        upd = self.repo_updated.get(repository_id)
        return RepositoryConfigInputs(
            repository_id=repository_id,
            organization_id=r["organization_id"],
            full_name=r["full_name"],
            default_branch=r["default_branch"],
            review_enabled=r["review_enabled"],
            use_org_defaults=r["use_org_defaults"],
            settings=self.repo_settings.get(repository_id),
            repository_modes=self.repo_modes.get(repository_id, {}),
            organization=self.org_defaults.get(r["organization_id"], OrganizationDefaultsInput()),
            updated_at=upd[0] if upd else None,
            updated_by=upd[1] if upd else None,
        )

    async def get_effective_config(self, repository_id: UUID) -> EffectiveRepositoryConfig | None:
        inputs = await self.get_config_inputs(repository_id)
        return resolve_effective_config(inputs) if inputs else None

    async def update_config(
        self, repository_id: UUID, update_data: RepositoryConfigUpdate, user_id: UUID
    ) -> None:
        r = self.repos_by_id[repository_id]
        if update_data.review_enabled is not None:
            r["review_enabled"] = update_data.review_enabled
        if update_data.use_org_defaults is not None:
            r["use_org_defaults"] = update_data.use_org_defaults
        modes = self.repo_modes.setdefault(repository_id, {})
        for item in update_data.agents or []:
            modes[AgentKind(item.agent)] = AgentMode(item.mode)
        settings = self.repo_settings.setdefault(repository_id, RepositorySettingsInput())
        if "confidence_threshold_override" in update_data.model_fields_set:
            settings.confidence_threshold_override = update_data.confidence_threshold_override
        if update_data.agent_timeout_ms is not None:
            settings.agent_timeout_ms = update_data.agent_timeout_ms
        if update_data.auto_fix_style is not None:
            settings.auto_fix_style = update_data.auto_fix_style
        if update_data.post_inline_comments is not None:
            settings.post_inline_comments = update_data.post_inline_comments
        if update_data.review_branches is not None:
            settings.review_branches = list(update_data.review_branches)
        user = self.users_by_id.get(user_id)
        actor = (user.name or user.github_login or user.email or str(user_id)) if user else str(user_id)
        self.repo_updated[repository_id] = (datetime.now(UTC), actor)

    async def get_review_defaults(self, organization_id: UUID) -> OrganizationDefaultsInput | None:
        if organization_id not in self.orgs:
            return None
        return self.org_defaults.setdefault(
            organization_id, OrganizationDefaultsInput(threshold=0.8, modes={})
        )

    async def update_review_defaults(
        self, organization_id: UUID, update_data: ReviewDefaultsUpdate, user_id: UUID
    ) -> None:
        org_def = self.org_defaults.setdefault(
            organization_id, OrganizationDefaultsInput(threshold=0.8, modes={})
        )
        if update_data.confidence_threshold is not None:
            org_def.threshold = update_data.confidence_threshold
        for item in update_data.agents or []:
            org_def.modes[AgentKind(item.agent)] = AgentMode(item.mode)

    # -- Reviews & Suggestions --
    async def list_reviews(
        self,
        scope: RepositoryScope,
        *,
        repository_id: UUID | None = None,
        status: list[ReviewStatus] | None = None,
        latest: bool = False,
        limit: int = 25,
        offset: int = 0,
    ) -> tuple[list[ReviewRecord], int]:
        rows = [
            r
            for r in self.reviews_by_id.values()
            if r.organization_id == scope.organization_id
            and (scope.repository_ids is None or r.repository_id in scope.repository_ids)
            and (repository_id is None or r.repository_id == repository_id)
            and (status is None or r.status in status)
        ]
        rows.sort(key=lambda r: r.created_at, reverse=True)
        if latest:
            seen_pr: set[tuple[UUID, int | None]] = set()
            deduped: list[ReviewRecord] = []
            for r in rows:
                key = (r.repository_id, r.pr_number)
                if r.pr_number is not None:
                    if key in seen_pr:
                        continue
                    seen_pr.add(key)
                deduped.append(r)
            rows = deduped
        return rows[offset : offset + limit], len(rows)

    async def get_review(self, scope: RepositoryScope, review_id: UUID) -> ReviewRecord | None:
        r = self.reviews_by_id.get(review_id)
        if r is None or r.organization_id != scope.organization_id:
            return None
        if scope.repository_ids is not None and r.repository_id not in scope.repository_ids:
            return None
        return r

    async def active_for_pull_request(self, repository_id: UUID, pr_number: int) -> list[ReviewRecord]:
        return [
            r
            for r in self.reviews_by_id.values()
            if r.repository_id == repository_id
            and r.pr_number == pr_number
            and r.status in ("queued", "running")
        ]

    async def find_by_check_run(self, check_run_id: int) -> ReviewRecord | None:
        return next((r for r in self.reviews_by_id.values() if r.github_check_run_id == check_run_id), None)

    async def record_check_run(
        self, review_id: UUID, *, check_run_id: int, conclusion: CheckConclusion
    ) -> None:
        r = self.reviews_by_id.get(review_id)
        if r is not None:
            r.github_check_run_id = check_run_id
            r.check_conclusion = conclusion

    async def record_started(
        self,
        *,
        job: ReviewJob,
        repository: RepositoryRecord,
        trigger: ReviewTrigger,
        head_sha: str,
        confidence_threshold: float,
        pr_number: int | None = None,
        pr_title: str | None = None,
        head_ref: str | None = None,
        base_ref: str | None = None,
    ) -> None:
        if job.review_id in self.reviews_by_id:
            return
        self.reviews_by_id[job.review_id] = ReviewRecord(
            review_id=job.review_id,
            organization_id=repository.organization_id,
            repository_id=repository.repository_id,
            repository_full_name=repository.full_name,
            trigger=trigger,
            head_sha=head_sha,
            status="queued",
            confidence_threshold=confidence_threshold,
            created_at=job.created_at,
            pr_number=pr_number,
            pr_title=pr_title,
            head_ref=head_ref,
            base_ref=base_ref,
        )

    async def suggestions_for_review(self, review_id: UUID) -> list[SuggestionRecord]:
        return [s for s in self.suggestions_by_id.values() if s.review_id == review_id]

    async def find_suggestion_by_finding(
        self, scope: RepositoryScope, finding_id: UUID
    ) -> SuggestionRecord | None:
        for s in self.suggestions_by_id.values():
            if s.finding_id != finding_id:
                continue
            r = self.reviews_by_id.get(s.review_id)
            if r is None or r.organization_id != scope.organization_id:
                return None
            if scope.repository_ids is not None and r.repository_id not in scope.repository_ids:
                return None
            return s
        return None

    async def record_posted(self, items: list[tuple[UUID, int]]) -> None:
        for sid, comment_id in items:
            s = self.suggestions_by_id.get(sid)
            if s is not None:
                s.github_comment_id = comment_id

    async def accept_suggestion(
        self, suggestion_id: UUID, *, user_id: UUID, commit_sha: str, at: datetime
    ) -> bool:
        s = self.suggestions_by_id.get(suggestion_id)
        if s is None or s.state != SuggestionState.PROPOSED:
            return False
        s.state = SuggestionState.ACCEPTED
        s.resolution_commit_sha = commit_sha
        return True

    async def reject_suggestion(
        self,
        suggestion_id: UUID,
        *,
        user_id: UUID,
        reason: RejectionReason | None,
        comment: str | None,
        at: datetime,
    ) -> bool:
        s = self.suggestions_by_id.get(suggestion_id)
        if s is None or s.state != SuggestionState.PROPOSED:
            return False
        s.state = SuggestionState.REJECTED
        s.rejection_reason = reason
        return True

    # -- Audit --
    async def record_audit(
        self,
        *,
        organization_id: UUID | None,
        action: AuditAction,
        user_id: UUID | None = None,
        actor: str | None = None,
        target_type: AuditTargetType | None = None,
        target_id: str | None = None,
        ip: str | None = None,
        user_agent: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        ev = AuditEvent(
            event_id=uuid4(),
            action=action,
            user_id=user_id,
            actor=actor,
            target_type=target_type,
            target_id=target_id,
            ip=ip,
            user_agent=user_agent,
            metadata=metadata,
            created_at=datetime.now(UTC),
        )
        self.audit_events.append((organization_id, ev))

    async def list_audit_for_organization(
        self, organization_id: UUID, *, limit: int = 50, before: datetime | None = None
    ) -> list[AuditEvent]:
        items = [
            ev
            for oid, ev in self.audit_events
            if oid == organization_id and (before is None or ev.created_at < before)
        ]
        items.sort(key=lambda ev: ev.created_at, reverse=True)
        return items[:limit]


def seed_dev_stores(stores: InMemoryStores, dev_repo: tuple[str, int] | None = None) -> None:
    org_id = UUID(SEED_IDS["organizations"]["code_sentinel"])
    inst_id = UUID(SEED_IDS["installations"]["code_sentinel"])
    repo_id = UUID(SEED_IDS["repositories"]["consumer_api"])
    user_id = UUID(SEED_IDS["users"]["octo_dev"])
    full_name, gh_repo_id = dev_repo or ("code-sentinel/consumer-api", 123456789)

    stores.orgs[org_id] = {
        "github_org_id": 9001,
        "login": "code-sentinel",
        "display_name": "Code Sentinel",
        "account_type": "organization",
    }
    stores.org_defaults[org_id] = OrganizationDefaultsInput(threshold=0.8, modes={})
    stores.installations_by_id[inst_id] = InstallationSummary(
        installation_id=inst_id,
        organization_id=org_id,
        github_installation_id=777001,
        account_login="code-sentinel",
        account_type="organization",
        suspended=False,
        repository_count=1,
    )
    stores.repos_by_id[repo_id] = {
        "repository_id": repo_id,
        "organization_id": org_id,
        "installation_id": inst_id,
        "github_repo_id": gh_repo_id,
        "full_name": full_name,
        "default_branch": "main",
        "primary_language": "python",
        "is_private": True,
        "review_enabled": True,
        "use_org_defaults": True,
        "removed_at": None,
    }
    stores.users_by_id[user_id] = UserRecord(
        user_id=user_id,
        github_user_id=42001,
        github_login="octo-dev",
        email="octo@code-sentinel.dev",
        name="Octo Dev",
        memberships=[
            MembershipRecord(
                organization_id=org_id,
                display_name="Code Sentinel",
                role=OrgRole.ADMIN,
            )
        ],
    )


class SqlStores:
    """PostgreSQL + Supabase Auth implementation over cs_db async sessions."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = session_factory
        self.repositories = self
        self.installations = self
        self.repository_config = self
        self.users = self
        self.sessions = self
        self.reviews = self
        self.suggestions = self
        self.audit = self

    async def is_active(self, session_id: UUID) -> bool:
        async with self._sessions() as session:
            val = (
                await session.execute(text("SELECT private.session_is_active(:sid)"), {"sid": session_id})
            ).scalar()
            return bool(val)

    async def has_authenticator(self, user_id: UUID) -> bool:
        async with self._sessions() as session:
            val = (
                await session.execute(text("SELECT private.user_has_totp(:uid)"), {"uid": user_id})
            ).scalar()
            return bool(val)

    async def touch(
        self, *, session_id: UUID, user_id: UUID, ip: str | None, user_agent: str | None, at_ms: float
    ) -> None:
        at = datetime.fromtimestamp(at_ms / 1000.0, tz=UTC)
        async with self._sessions() as session:
            stmt = (
                pg_insert(SessionActivityRow)
                .values(session_id=session_id, user_id=user_id, ip=ip, user_agent=user_agent, last_seen_at=at)
                .on_conflict_do_update(
                    index_elements=[SessionActivityRow.session_id],
                    set_={"ip": ip, "user_agent": user_agent, "last_seen_at": at},
                )
            )
            await session.execute(stmt)
            await session.commit()

    async def list_for_user(self, user_id: UUID) -> list[SessionRecord]:
        async with self._sessions() as session:
            rows = (
                (
                    await session.execute(
                        text(
                            "SELECT id, created_at, last_active_at, user_agent, ip "
                            "FROM private.user_sessions(:uid)"
                        ),
                        {"uid": user_id},
                    )
                )
                .mappings()
                .all()
            )
            act_rows = (
                (
                    await session.execute(
                        select(SessionActivityRow).where(SessionActivityRow.user_id == user_id)
                    )
                )
                .scalars()
                .all()
            )
            act_map = {row.session_id: row for row in act_rows}
            active_ids = {row["id"] for row in rows}
            stale_ids = [sid for sid in act_map if sid not in active_ids]
            if stale_ids:
                await session.execute(
                    delete(SessionActivityRow).where(SessionActivityRow.session_id.in_(stale_ids))
                )
                await session.commit()
            out: list[SessionRecord] = []
            for row in rows:
                act = act_map.get(row["id"])
                out.append(
                    SessionRecord(
                        session_id=row["id"],
                        created_at=row["created_at"],
                        last_active_at=act.last_seen_at if act else row["last_active_at"],
                        user_agent=(act.user_agent if act and act.user_agent else row["user_agent"]),
                        ip=(act.ip if act and act.ip else row["ip"]),
                    )
                )
            return out

    async def revoke(self, user_id: UUID, session_id: UUID) -> bool:
        async with self._sessions() as session:
            ok = (
                await session.execute(
                    text("SELECT private.revoke_session(:uid, :sid)"),
                    {"uid": user_id, "sid": session_id},
                )
            ).scalar()
            if ok:
                await session.execute(
                    delete(SessionActivityRow).where(SessionActivityRow.session_id == session_id)
                )
                await session.commit()
            return bool(ok)

    async def find_by_id(self, user_id: UUID) -> UserRecord | None:
        async with self._sessions() as session:
            user = (await session.execute(select(UserRow).where(UserRow.id == user_id))).scalar_one_or_none()
            if user is None:
                return None
            mem_rows = (
                await session.execute(
                    select(OrganizationMemberRow, OrganizationRow.display_name)
                    .join(OrganizationRow, OrganizationRow.id == OrganizationMemberRow.organization_id)
                    .where(OrganizationMemberRow.user_id == user_id)
                )
            ).all()
            repo_rows = (
                await session.execute(
                    select(RepositoryMemberRow.repository_id, RepositoryRow.organization_id)
                    .join(RepositoryRow, RepositoryRow.id == RepositoryMemberRow.repository_id)
                    .where(RepositoryMemberRow.user_id == user_id, RepositoryRow.removed_at.is_(None))
                )
            ).all()
            by_org: dict[UUID, list[UUID]] = {}
            for repo_id, org_id in repo_rows:
                by_org.setdefault(org_id, []).append(repo_id)

            memberships = [
                MembershipRecord(
                    organization_id=mem.organization_id,
                    display_name=disp,
                    role=OrgRole(mem.role),
                    repository_ids=by_org.get(mem.organization_id, []) if mem.role == "member" else None,
                )
                for mem, disp in mem_rows
            ]
            return UserRecord(
                user_id=user.id,
                github_user_id=user.github_user_id,
                github_login=user.github_login,
                email=user.email,
                name=user.name,
                avatar_url=user.avatar_url,
                memberships=memberships,
            )

    async def find_by_github_id(self, github_user_id: int) -> UserRecord | None:
        async with self._sessions() as session:
            uid = (
                await session.execute(select(UserRow.id).where(UserRow.github_user_id == github_user_id))
            ).scalar_one_or_none()
        return await self.find_by_id(uid) if uid else None

    async def record_sign_in(
        self, *, user_id: UUID, email: str | None, name: str | None, avatar_url: str | None, at_ms: float
    ) -> None:
        at = datetime.fromtimestamp(at_ms / 1000.0, tz=UTC)
        async with self._sessions() as session:
            stmt = (
                pg_insert(UserRow)
                .values(id=user_id, email=email, name=name, avatar_url=avatar_url, last_seen_at=at)
                .on_conflict_do_update(
                    index_elements=[UserRow.id],
                    set_={
                        "email": email,
                        "name": name,
                        "avatar_url": avatar_url,
                        "last_seen_at": at,
                    },
                )
            )
            await session.execute(stmt)
            await session.commit()

    async def link_github(self, user_id: UUID, *, github_user_id: int, login: str) -> None:
        async with self._sessions() as session:
            other = (
                await session.execute(
                    select(UserRow.id).where(UserRow.github_user_id == github_user_id, UserRow.id != user_id)
                )
            ).scalar_one_or_none()
            if other is not None:
                raise GithubAccountTakenError()
            await session.execute(
                update(UserRow)
                .where(UserRow.id == user_id)
                .values(github_user_id=github_user_id, github_login=login)
            )
            await session.commit()

    async def set_membership(
        self, *, user_id: UUID, organization_id: UUID, role: OrgRole, repository_ids: list[UUID] | None = None
    ) -> None:
        async with self._sessions() as session:
            stmt = (
                pg_insert(OrganizationMemberRow)
                .values(organization_id=organization_id, user_id=user_id, role=role.value)
                .on_conflict_do_update(
                    index_elements=[OrganizationMemberRow.organization_id, OrganizationMemberRow.user_id],
                    set_={"role": role.value},
                )
            )
            await session.execute(stmt)
            if repository_ids is not None:
                await session.execute(
                    delete(RepositoryMemberRow).where(
                        RepositoryMemberRow.user_id == user_id,
                        RepositoryMemberRow.repository_id.in_(
                            select(RepositoryRow.id).where(RepositoryRow.organization_id == organization_id)
                        ),
                    )
                )
                for rid in repository_ids:
                    session.add(RepositoryMemberRow(repository_id=rid, user_id=user_id))
            await session.commit()

    async def upsert_installation(
        self,
        *,
        github_installation_id: int,
        account: InstallationAccount,
        suspended_at: datetime | None = None,
    ) -> tuple[UUID, UUID]:
        async with self._sessions() as session:
            org = (
                await session.execute(
                    select(OrganizationRow).where(OrganizationRow.github_org_id == account.github_id)
                )
            ).scalar_one_or_none()
            if org is None:
                org = OrganizationRow(
                    github_org_id=account.github_id,
                    github_org_login=account.login,
                    display_name=account.login,
                    account_type=account.type,
                )
                session.add(org)
                await session.flush()
            inst = (
                await session.execute(
                    select(GithubInstallationRow).where(
                        GithubInstallationRow.github_installation_id == github_installation_id
                    )
                )
            ).scalar_one_or_none()
            if inst is None:
                inst = GithubInstallationRow(
                    organization_id=org.id,
                    github_installation_id=github_installation_id,
                    account_login=account.login,
                    suspended_at=suspended_at,
                )
                session.add(inst)
                await session.flush()
            else:
                inst.account_login = account.login
                inst.suspended_at = suspended_at
                inst.uninstalled_at = None
            await session.commit()
            return org.id, inst.id

    async def set_suspended(self, github_installation_id: int, at: datetime | None) -> None:
        async with self._sessions() as session:
            await session.execute(
                update(GithubInstallationRow)
                .where(GithubInstallationRow.github_installation_id == github_installation_id)
                .values(suspended_at=at)
            )
            await session.commit()

    async def mark_uninstalled(self, github_installation_id: int, at: datetime) -> None:
        async with self._sessions() as session:
            inst = (
                await session.execute(
                    select(GithubInstallationRow).where(
                        GithubInstallationRow.github_installation_id == github_installation_id
                    )
                )
            ).scalar_one_or_none()
            if inst is not None:
                inst.uninstalled_at = at
                await session.execute(
                    update(RepositoryRow)
                    .where(
                        RepositoryRow.github_installation_id == inst.id, RepositoryRow.removed_at.is_(None)
                    )
                    .values(removed_at=at)
                )
                await session.commit()

    async def sync_repositories(
        self, github_installation_id: int, repos: list[SyncedRepository], now: datetime
    ) -> None:
        async with self._sessions() as session:
            inst = (
                await session.execute(
                    select(GithubInstallationRow).where(
                        GithubInstallationRow.github_installation_id == github_installation_id
                    )
                )
            ).scalar_one_or_none()
            if inst is None:
                return
            incoming_ids = {r.github_repo_id for r in repos}
            if incoming_ids:
                await session.execute(
                    update(RepositoryRow)
                    .where(
                        RepositoryRow.github_installation_id == inst.id,
                        RepositoryRow.removed_at.is_(None),
                        RepositoryRow.github_repo_id.notin_(incoming_ids),
                    )
                    .values(removed_at=now)
                )
            else:
                await session.execute(
                    update(RepositoryRow)
                    .where(
                        RepositoryRow.github_installation_id == inst.id, RepositoryRow.removed_at.is_(None)
                    )
                    .values(removed_at=now)
                )
            for sr in repos:
                stmt = (
                    pg_insert(RepositoryRow)
                    .values(
                        organization_id=inst.organization_id,
                        github_installation_id=inst.id,
                        github_repo_id=sr.github_repo_id,
                        full_name=sr.full_name,
                        default_branch=sr.default_branch,
                        primary_language=sr.primary_language,
                        is_private=sr.is_private,
                        removed_at=None,
                    )
                    .on_conflict_do_update(
                        index_elements=[RepositoryRow.github_repo_id],
                        set_={
                            "full_name": sr.full_name,
                            "default_branch": sr.default_branch,
                            "primary_language": sr.primary_language,
                            "is_private": sr.is_private,
                            "removed_at": None,
                        },
                    )
                )
                await session.execute(stmt)
            await session.commit()

    async def list_installations_for_user(self, user_id: UUID) -> list[InstallationSummary]:
        async with self._sessions() as session:
            rows = (
                (
                    await session.execute(
                        text(
                            """
                        SELECT gi.id, gi.organization_id, gi.github_installation_id, gi.account_login,
                               o.account_type::text AS account_type,
                               (gi.suspended_at IS NOT NULL) AS suspended,
                               count(r.id) FILTER (WHERE r.removed_at IS NULL) AS repo_count
                          FROM github_installations gi
                          JOIN organizations o ON o.id = gi.organization_id
                          JOIN organization_members om ON om.organization_id = gi.organization_id
                          LEFT JOIN repositories r ON r.github_installation_id = gi.id
                         WHERE om.user_id = :uid AND gi.uninstalled_at IS NULL
                         GROUP BY gi.id, o.account_type
                         ORDER BY gi.account_login
                        """
                        ),
                        {"uid": user_id},
                    )
                )
                .mappings()
                .all()
            )
            return [
                InstallationSummary(
                    installation_id=r["id"],
                    organization_id=r["organization_id"],
                    github_installation_id=int(r["github_installation_id"]),
                    account_login=r["account_login"],
                    account_type=r["account_type"],
                    suspended=bool(r["suspended"]),
                    repository_count=int(r["repo_count"]),
                )
                for r in rows
            ]

    async def get_github_tokens(self, user_id: UUID) -> SealedGithubTokens | None:
        async with self._sessions() as session:
            row = (
                await session.execute(select(GithubUserTokenRow).where(GithubUserTokenRow.user_id == user_id))
            ).scalar_one_or_none()
            if row is None:
                return None
            return SealedGithubTokens(
                access_token_sealed=row.access_token_sealed,
                refresh_token_sealed=row.refresh_token_sealed,
                expires_at=row.expires_at,
                refresh_expires_at=row.refresh_expires_at,
            )

    async def save_github_tokens(self, user_id: UUID, tokens: SealedGithubTokens) -> None:
        async with self._sessions() as session:
            stmt = (
                pg_insert(GithubUserTokenRow)
                .values(
                    user_id=user_id,
                    access_token_sealed=tokens.access_token_sealed,
                    refresh_token_sealed=tokens.refresh_token_sealed,
                    expires_at=tokens.expires_at,
                    refresh_expires_at=tokens.refresh_expires_at,
                )
                .on_conflict_do_update(
                    index_elements=[GithubUserTokenRow.user_id],
                    set_={
                        "access_token_sealed": tokens.access_token_sealed,
                        "refresh_token_sealed": tokens.refresh_token_sealed,
                        "expires_at": tokens.expires_at,
                        "refresh_expires_at": tokens.refresh_expires_at,
                        "updated_at": datetime.now(UTC),
                    },
                )
            )
            await session.execute(stmt)
            await session.commit()

    async def find_by_github_repo_id(self, github_repo_id: int) -> RepositoryRecord | None:
        async with self._sessions() as session:
            row = (
                await session.execute(
                    select(RepositoryRow, GithubInstallationRow.github_installation_id)
                    .join(
                        GithubInstallationRow,
                        GithubInstallationRow.id == RepositoryRow.github_installation_id,
                    )
                    .where(
                        RepositoryRow.github_repo_id == github_repo_id,
                        RepositoryRow.removed_at.is_(None),
                        GithubInstallationRow.uninstalled_at.is_(None),
                        GithubInstallationRow.suspended_at.is_(None),
                    )
                )
            ).first()
            if row is None:
                return None
            r, gh_inst_num = row
            return RepositoryRecord(
                repository_id=r.id,
                organization_id=r.organization_id,
                github_installation_id=r.github_installation_id,
                github_installation_number=int(gh_inst_num),
                github_repo_id=int(r.github_repo_id),
                full_name=r.full_name,
                review_enabled=r.review_enabled,
            )

    async def find_for_organization(
        self, scope: RepositoryScope, repository_id: UUID
    ) -> RepositoryRecord | None:
        if scope.repository_ids is not None and repository_id not in scope.repository_ids:
            return None
        async with self._sessions() as session:
            row = (
                await session.execute(
                    select(RepositoryRow, GithubInstallationRow.github_installation_id)
                    .join(
                        GithubInstallationRow,
                        GithubInstallationRow.id == RepositoryRow.github_installation_id,
                    )
                    .where(
                        RepositoryRow.id == repository_id,
                        RepositoryRow.organization_id == scope.organization_id,
                        RepositoryRow.removed_at.is_(None),
                        GithubInstallationRow.uninstalled_at.is_(None),
                        GithubInstallationRow.suspended_at.is_(None),
                    )
                )
            ).first()
            if row is None:
                return None
            r, gh_inst_num = row
            return RepositoryRecord(
                repository_id=r.id,
                organization_id=r.organization_id,
                github_installation_id=r.github_installation_id,
                github_installation_number=int(gh_inst_num),
                github_repo_id=int(r.github_repo_id),
                full_name=r.full_name,
                review_enabled=r.review_enabled,
            )

    async def list_for_organization(self, scope: RepositoryScope) -> list[RepositorySummary]:
        async with self._sessions() as session:
            q = (
                select(RepositoryRow)
                .where(
                    RepositoryRow.organization_id == scope.organization_id, RepositoryRow.removed_at.is_(None)
                )
                .order_by(RepositoryRow.full_name)
            )
            if scope.repository_ids is not None:
                if not scope.repository_ids:
                    return []
                q = q.where(RepositoryRow.id.in_(scope.repository_ids))
            rows = (await session.execute(q)).scalars().all()
            return [
                RepositorySummary(
                    repository_id=r.id,
                    full_name=r.full_name,
                    default_branch=r.default_branch,
                    is_private=r.is_private,
                    primary_language=r.primary_language,
                    review_enabled=r.review_enabled,
                )
                for r in rows
            ]

    async def get_config_inputs(self, repository_id: UUID) -> RepositoryConfigInputs | None:
        async with self._sessions() as session:
            repo = (
                await session.execute(
                    select(RepositoryRow).where(
                        RepositoryRow.id == repository_id, RepositoryRow.removed_at.is_(None)
                    )
                )
            ).scalar_one_or_none()
            if repo is None:
                return None
            org = (
                await session.execute(
                    select(OrganizationRow).where(OrganizationRow.id == repo.organization_id)
                )
            ).scalar_one()
            settings_row = (
                await session.execute(
                    select(RepositorySettingRow).where(RepositorySettingRow.repository_id == repository_id)
                )
            ).scalar_one_or_none()
            repo_modes_rows = (
                (
                    await session.execute(
                        select(RepositoryAgentConfigRow).where(
                            RepositoryAgentConfigRow.repository_id == repository_id
                        )
                    )
                )
                .scalars()
                .all()
            )
            org_modes_rows = (
                (
                    await session.execute(
                        select(OrganizationAgentDefaultRow).where(
                            OrganizationAgentDefaultRow.organization_id == repo.organization_id
                        )
                    )
                )
                .scalars()
                .all()
            )
            return RepositoryConfigInputs(
                repository_id=repo.id,
                organization_id=repo.organization_id,
                full_name=repo.full_name,
                default_branch=repo.default_branch,
                review_enabled=repo.review_enabled,
                use_org_defaults=repo.use_org_defaults,
                settings=(
                    RepositorySettingsInput(
                        confidence_threshold_override=(
                            float(settings_row.confidence_threshold_override)
                            if settings_row.confidence_threshold_override is not None
                            else None
                        ),
                        agent_timeout_ms=settings_row.agent_timeout_ms,
                        auto_fix_style=settings_row.auto_fix_style,
                        post_inline_comments=settings_row.post_inline_comments,
                        review_branches=list(settings_row.review_branches),
                    )
                    if settings_row
                    else None
                ),
                repository_modes={AgentKind(r.agent): AgentMode(r.mode) for r in repo_modes_rows},
                organization=OrganizationDefaultsInput(
                    threshold=float(org.default_confidence_threshold),
                    modes={AgentKind(r.agent): AgentMode(r.mode) for r in org_modes_rows},
                ),
                updated_at=settings_row.updated_at if settings_row else None,
            )

    async def get_effective_config(self, repository_id: UUID) -> EffectiveRepositoryConfig | None:
        inputs = await self.get_config_inputs(repository_id)
        return resolve_effective_config(inputs) if inputs else None

    async def update_config(
        self, repository_id: UUID, update_data: RepositoryConfigUpdate, user_id: UUID
    ) -> None:
        now = datetime.now(UTC)
        async with self._sessions() as session:
            if update_data.review_enabled is not None or update_data.use_org_defaults is not None:
                vals: dict[str, Any] = {}
                if update_data.review_enabled is not None:
                    vals["review_enabled"] = update_data.review_enabled
                if update_data.use_org_defaults is not None:
                    vals["use_org_defaults"] = update_data.use_org_defaults
                await session.execute(
                    update(RepositoryRow).where(RepositoryRow.id == repository_id).values(**vals)
                )

            for item in update_data.agents or []:
                stmt = (
                    pg_insert(RepositoryAgentConfigRow)
                    .values(
                        repository_id=repository_id,
                        agent=AgentKind(item.agent).value,
                        mode=AgentMode(item.mode).value,
                        updated_by=user_id,
                        updated_at=now,
                    )
                    .on_conflict_do_update(
                        index_elements=[
                            RepositoryAgentConfigRow.repository_id,
                            RepositoryAgentConfigRow.agent,
                        ],
                        set_={"mode": AgentMode(item.mode).value, "updated_by": user_id, "updated_at": now},
                    )
                )
                await session.execute(stmt)

            s_vals: dict[str, Any] = {"updated_by": user_id, "updated_at": now}
            if "confidence_threshold_override" in update_data.model_fields_set:
                val = update_data.confidence_threshold_override
                s_vals["confidence_threshold_override"] = Decimal(str(val)) if val is not None else None
            if update_data.agent_timeout_ms is not None:
                s_vals["agent_timeout_ms"] = update_data.agent_timeout_ms
            if update_data.auto_fix_style is not None:
                s_vals["auto_fix_style"] = update_data.auto_fix_style
            if update_data.post_inline_comments is not None:
                s_vals["post_inline_comments"] = update_data.post_inline_comments
            if update_data.review_branches is not None:
                s_vals["review_branches"] = list(update_data.review_branches)

            s_stmt = (
                pg_insert(RepositorySettingRow)
                .values(repository_id=repository_id, **s_vals)
                .on_conflict_do_update(
                    index_elements=[RepositorySettingRow.repository_id],
                    set_=s_vals,
                )
            )
            await session.execute(s_stmt)
            await session.commit()

    async def get_review_defaults(self, organization_id: UUID) -> OrganizationDefaultsInput | None:
        async with self._sessions() as session:
            org = (
                await session.execute(select(OrganizationRow).where(OrganizationRow.id == organization_id))
            ).scalar_one_or_none()
            if org is None:
                return None
            rows = (
                (
                    await session.execute(
                        select(OrganizationAgentDefaultRow).where(
                            OrganizationAgentDefaultRow.organization_id == organization_id
                        )
                    )
                )
                .scalars()
                .all()
            )
            return OrganizationDefaultsInput(
                threshold=float(org.default_confidence_threshold),
                modes={AgentKind(r.agent): AgentMode(r.mode) for r in rows},
            )

    async def update_review_defaults(
        self, organization_id: UUID, update_data: ReviewDefaultsUpdate, user_id: UUID
    ) -> None:
        now = datetime.now(UTC)
        async with self._sessions() as session:
            if update_data.confidence_threshold is not None:
                await session.execute(
                    update(OrganizationRow)
                    .where(OrganizationRow.id == organization_id)
                    .values(
                        default_confidence_threshold=Decimal(str(update_data.confidence_threshold)),
                        updated_at=now,
                    )
                )
            for item in update_data.agents or []:
                stmt = (
                    pg_insert(OrganizationAgentDefaultRow)
                    .values(
                        organization_id=organization_id,
                        agent=AgentKind(item.agent).value,
                        mode=AgentMode(item.mode).value,
                        updated_by=user_id,
                        updated_at=now,
                    )
                    .on_conflict_do_update(
                        index_elements=[
                            OrganizationAgentDefaultRow.organization_id,
                            OrganizationAgentDefaultRow.agent,
                        ],
                        set_={"mode": AgentMode(item.mode).value, "updated_by": user_id, "updated_at": now},
                    )
                )
                await session.execute(stmt)
            await session.commit()

    async def list_reviews(
        self,
        scope: RepositoryScope,
        *,
        repository_id: UUID | None = None,
        status: list[ReviewStatus] | None = None,
        latest: bool = False,
        limit: int = 25,
        offset: int = 0,
    ) -> tuple[list[ReviewRecord], int]:
        if scope.repository_ids is not None and len(scope.repository_ids) == 0:
            return [], 0
        async with self._sessions() as session:
            q = (
                select(ReviewRow, RepositoryRow.full_name)
                .join(RepositoryRow, RepositoryRow.id == ReviewRow.repository_id)
                .where(ReviewRow.organization_id == scope.organization_id)
                .order_by(ReviewRow.created_at.desc())
            )
            if scope.repository_ids is not None:
                q = q.where(ReviewRow.repository_id.in_(scope.repository_ids))
            if repository_id is not None:
                q = q.where(ReviewRow.repository_id == repository_id)
            if status:
                q = q.where(ReviewRow.status.in_([s.value for s in status]))
            rows = (await session.execute(q)).all()
            records = [_to_review_record(r, full_name) for r, full_name in rows]
            if latest:
                seen_pr: set[tuple[UUID, int | None]] = set()
                deduped: list[ReviewRecord] = []
                for rec in records:
                    if rec.pr_number is not None:
                        k = (rec.repository_id, rec.pr_number)
                        if k in seen_pr:
                            continue
                        seen_pr.add(k)
                    deduped.append(rec)
                records = deduped
            return records[offset : offset + limit], len(records)

    async def get_review(self, scope: RepositoryScope, review_id: UUID) -> ReviewRecord | None:
        if scope.repository_ids is not None and len(scope.repository_ids) == 0:
            return None
        async with self._sessions() as session:
            q = (
                select(ReviewRow, RepositoryRow.full_name)
                .join(RepositoryRow, RepositoryRow.id == ReviewRow.repository_id)
                .where(ReviewRow.id == review_id, ReviewRow.organization_id == scope.organization_id)
            )
            if scope.repository_ids is not None:
                q = q.where(ReviewRow.repository_id.in_(scope.repository_ids))
            row = (await session.execute(q)).first()
            return _to_review_record(row[0], row[1]) if row else None

    async def active_for_pull_request(self, repository_id: UUID, pr_number: int) -> list[ReviewRecord]:
        async with self._sessions() as session:
            rows = (
                await session.execute(
                    select(ReviewRow, RepositoryRow.full_name)
                    .join(RepositoryRow, RepositoryRow.id == ReviewRow.repository_id)
                    .where(
                        ReviewRow.repository_id == repository_id,
                        ReviewRow.pr_number == pr_number,
                        ReviewRow.status.in_(("queued", "running")),
                    )
                )
            ).all()
            return [_to_review_record(r, full_name) for r, full_name in rows]

    async def find_by_check_run(self, check_run_id: int) -> ReviewRecord | None:
        async with self._sessions() as session:
            row = (
                await session.execute(
                    select(ReviewRow, RepositoryRow.full_name)
                    .join(RepositoryRow, RepositoryRow.id == ReviewRow.repository_id)
                    .where(ReviewRow.github_check_run_id == check_run_id)
                )
            ).first()
            return _to_review_record(row[0], row[1]) if row else None

    async def record_check_run(
        self, review_id: UUID, *, check_run_id: int, conclusion: CheckConclusion
    ) -> None:
        async with self._sessions() as session:
            await session.execute(
                update(ReviewRow)
                .where(ReviewRow.id == review_id)
                .values(github_check_run_id=check_run_id, check_conclusion=conclusion.value)
            )
            await session.commit()

    async def record_started(self, **_kwargs: Any) -> None:
        # In Postgres mode, the orchestrator's SqlJobStore owns the reviews row.
        return

    async def suggestions_for_review(self, review_id: UUID) -> list[SuggestionRecord]:
        async with self._sessions() as session:
            rows = (
                (
                    await session.execute(
                        text(
                            """
                        SELECT s.id AS suggestion_id, s.finding_id, f.review_id, r.repository_id,
                               f.agent::text AS agent, f.rule_id, f.title, f.file_path,
                               f.line_start, f.line_end, s.kind::text AS kind, s.state::text AS state,
                               s.original_snippet, s.suggested_snippet, r.head_sha, r.pr_number,
                               s.explanation, s.github_comment_id, s.resolution_commit_sha,
                               s.rejection_reason::text AS rejection_reason
                          FROM suggestions s
                          JOIN findings f ON f.id = s.finding_id
                          JOIN reviews r ON r.id = f.review_id
                         WHERE f.review_id = :rid
                        """
                        ),
                        {"rid": review_id},
                    )
                )
                .mappings()
                .all()
            )
            return [_to_suggestion_record(row) for row in rows]

    async def find_suggestion_by_finding(
        self, scope: RepositoryScope, finding_id: UUID
    ) -> SuggestionRecord | None:
        async with self._sessions() as session:
            row = (
                (
                    await session.execute(
                        text(
                            """
                        SELECT s.id AS suggestion_id, s.finding_id, f.review_id, r.repository_id,
                               f.agent::text AS agent, f.rule_id, f.title, f.file_path,
                               f.line_start, f.line_end, s.kind::text AS kind, s.state::text AS state,
                               s.original_snippet, s.suggested_snippet, r.head_sha, r.pr_number,
                               s.explanation, s.github_comment_id, s.resolution_commit_sha,
                               s.rejection_reason::text AS rejection_reason
                          FROM suggestions s
                          JOIN findings f ON f.id = s.finding_id
                          JOIN reviews r ON r.id = f.review_id
                         WHERE f.id = :fid AND r.organization_id = :oid
                        """
                        ),
                        {"fid": finding_id, "oid": scope.organization_id},
                    )
                )
                .mappings()
                .first()
            )
            if row is None:
                return None
            if scope.repository_ids is not None and row["repository_id"] not in scope.repository_ids:
                return None
            return _to_suggestion_record(row)

    async def record_posted(self, items: list[tuple[UUID, int]]) -> None:
        if not items:
            return
        async with self._sessions() as session:
            for sid, cid in items:
                await session.execute(
                    update(SuggestionRow)
                    .where(SuggestionRow.id == sid)
                    .values(posted_to_github=True, github_comment_id=cid)
                )
            await session.commit()

    async def accept_suggestion(
        self, suggestion_id: UUID, *, user_id: UUID, commit_sha: str, at: datetime
    ) -> bool:
        async with self._sessions() as session:
            res = await session.execute(
                update(SuggestionRow)
                .where(SuggestionRow.id == suggestion_id, SuggestionRow.state == "proposed")
                .values(
                    state="accepted",
                    resolved_by_user_id=user_id,
                    resolved_at=at,
                    resolution_commit_sha=commit_sha,
                )
            )
            await session.commit()
            rowcount = cast(CursorResult[Any], res).rowcount
            return bool(rowcount and rowcount > 0)

    async def reject_suggestion(
        self,
        suggestion_id: UUID,
        *,
        user_id: UUID,
        reason: RejectionReason | None,
        comment: str | None,
        at: datetime,
    ) -> bool:
        async with self._sessions() as session:
            res = await session.execute(
                update(SuggestionRow)
                .where(SuggestionRow.id == suggestion_id, SuggestionRow.state == "proposed")
                .values(
                    state="rejected",
                    resolved_by_user_id=user_id,
                    resolved_at=at,
                    rejection_reason=reason.value if reason else None,
                    rejection_comment=comment,
                )
            )
            await session.commit()
            rowcount = cast(CursorResult[Any], res).rowcount
            return bool(rowcount and rowcount > 0)

    async def record_audit(
        self,
        *,
        organization_id: UUID | None,
        action: AuditAction,
        user_id: UUID | None = None,
        actor: str | None = None,
        target_type: AuditTargetType | None = None,
        target_id: str | None = None,
        ip: str | None = None,
        user_agent: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        async with self._sessions() as session:
            session.add(
                AuditEventRow(
                    organization_id=organization_id,
                    user_id=user_id,
                    action=action.value,
                    target_type=target_type.value if target_type else None,
                    target_id=target_id,
                    ip=ip,
                    user_agent=user_agent,
                    metadata_json=metadata,
                )
            )
            await session.commit()

    async def list_audit_for_organization(
        self, organization_id: UUID, *, limit: int = 50, before: datetime | None = None
    ) -> list[AuditEvent]:
        async with self._sessions() as session:
            q = (
                select(AuditEventRow, UserRow.name, UserRow.github_login, UserRow.email)
                .outerjoin(UserRow, UserRow.id == AuditEventRow.user_id)
                .where(AuditEventRow.organization_id == organization_id)
                .order_by(AuditEventRow.created_at.desc())
                .limit(limit)
            )
            if before is not None:
                q = q.where(AuditEventRow.created_at < before)
            rows = (await session.execute(q)).all()
            return [
                AuditEvent(
                    event_id=ev.id,
                    action=AuditAction(ev.action),
                    user_id=ev.user_id,
                    actor=u_name or u_login or u_email,
                    target_type=AuditTargetType(ev.target_type) if ev.target_type else None,
                    target_id=ev.target_id,
                    ip=ev.ip,
                    user_agent=ev.user_agent,
                    metadata=ev.metadata_json,
                    created_at=ev.created_at,
                )
                for ev, u_name, u_login, u_email in rows
            ]


def _to_review_record(row: ReviewRow, full_name: str) -> ReviewRecord:
    return ReviewRecord(
        review_id=row.id,
        organization_id=row.organization_id,
        repository_id=row.repository_id,
        repository_full_name=full_name,
        trigger=ReviewTrigger(row.trigger),
        head_sha=row.head_sha,
        status=row.status,  # type: ignore[arg-type]
        confidence_threshold=float(row.confidence_threshold),
        created_at=row.created_at,
        pr_number=row.pr_number,
        pr_title=row.pr_title,
        head_ref=row.head_ref,
        base_ref=row.base_ref,
        github_check_run_id=int(row.github_check_run_id) if row.github_check_run_id is not None else None,
        check_conclusion=CheckConclusion(row.check_conclusion) if row.check_conclusion else None,
        duration_ms=row.duration_ms,
        started_at=row.started_at,
        report=CombinedReport.model_validate(row.report) if row.report else None,
        agent_progress=(
            [AgentRunSummary.model_validate(item) for item in row.agent_progress]
            if isinstance(row.agent_progress, list)
            else None
        ),
    )


def _to_suggestion_record(row: Any) -> SuggestionRecord:
    return SuggestionRecord(
        suggestion_id=row["suggestion_id"],
        finding_id=row["finding_id"],
        review_id=row["review_id"],
        repository_id=row["repository_id"],
        agent=AgentKind(row["agent"]),
        rule_id=row["rule_id"],
        title=row["title"],
        file_path=row["file_path"],
        line_start=int(row["line_start"]),
        line_end=int(row["line_end"]),
        kind=SuggestionKind(row["kind"]),
        state=SuggestionState(row["state"]),
        original_snippet=row["original_snippet"],
        suggested_snippet=row["suggested_snippet"],
        head_sha=row["head_sha"],
        pr_number=row["pr_number"],
        explanation=row["explanation"],
        github_comment_id=int(row["github_comment_id"]) if row["github_comment_id"] is not None else None,
        resolution_commit_sha=row["resolution_commit_sha"],
        rejection_reason=RejectionReason(row["rejection_reason"]) if row["rejection_reason"] else None,
    )
