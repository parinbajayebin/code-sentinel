from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import JSONResponse

from cs_contracts import (
    ALL_AGENTS,
    AgentHealthViewStatus,
    AgentKind,
    AgentResult,
    AgentResultEntry,
    AgentRunStatus,
    AgentsHealth,
    AgentsHealthItem,
    ApplyAllFixesResult,
    AuditAction,
    AuditEventList,
    AuditTargetType,
    BranchListResponse,
    CombinedReport,
    CurrentUser,
    Finding,
    GatewayHealth,
    GithubLinkRequest,
    GithubLinkResult,
    InstallationListResponse,
    OrganizationMembership,
    OrgRole,
    PageInfo,
    PullRequestListItem,
    PullRequestListResponse,
    PullRequestReviewRequest,
    RejectSuggestionRequest,
    Repository,
    RepositoryConfigUpdate,
    RepositoryListResponse,
    ReviewAccepted,
    ReviewDefaultsUpdate,
    ReviewDetail,
    ReviewListItem,
    ReviewListResponse,
    ReviewStatus,
    ReviewSummary,
    ReviewTrigger,
    Session,
    SessionList,
    Severity,
    SuggestionDecision,
)
from cs_contracts import (
    Installation as WireInstallation,
)
from cs_contracts import (
    InstallationSummary as WireInstallationSummary,
)
from cs_service_kit import (
    HttpError,
    Logger,
    bad_gateway,
    bad_request,
    check_dependency,
    not_found,
    unauthorized,
    unprocessable,
)

from .auth import Authenticator, Principal, StepUpPolicy, assert_step_up, scope_of
from .effective_config import (
    apply_repository_config_update,
    apply_review_defaults_update,
    resolve_agent_settings,
    resolve_effective_config,
    to_repository_config,
    to_review_defaults,
)
from .github_client import (
    GitHubClient,
    GithubNotLinkedError,
    HttpGitHubUserClient,
    InstallationSync,
    PullRequestRef,
    RepositoryRef,
)
from .github_ops import ReviewPublisher, apply_all_fixes, commit_suggestion
from .orchestrator_client import OrchestratorCallError, OrchestratorClientLike
from .rate_limits import GatewayRateLimits
from .stores import GithubAccountTakenError, ReviewRecord, SuggestionRecord
from .webhooks import matches_review_branches, start_pull_request_review

EMPTY_SUMMARY = ReviewSummary(
    critical_count=0, warning_count=0, info_count=0, auto_fixed_count=0, suggested_fix_count=0
)
_RANK = {Severity.CRITICAL: 3, Severity.WARNING: 2, Severity.INFO: 1}
_OPEN_PULLS_LIMIT = 50
_BRANCHES_LIMIT = 300
_RERUN_GUARD_S = 30.0


def _api_status(status: str) -> ReviewStatus:
    return ReviewStatus.FAILED if status == "cancelled" else ReviewStatus(status)


def agent_results(record: ReviewRecord) -> list[AgentResultEntry]:
    report = record.report
    is_running = record.status in ("queued", "running")
    posted = [f for f in (report.findings if report else []) if f.confidence >= record.confidence_threshold]
    out: list[AgentResultEntry] = []
    for agent in ALL_AGENTS:
        run = next((r for r in (report.agent_runs if report else []) if AgentKind(r.agent) == agent), None)
        if run is None:
            out.append(
                AgentResultEntry(
                    agent=agent,
                    result=AgentResult.RUNNING if (is_running and report is None) else AgentResult.NOT_RUN,
                )
            )
            continue
        if AgentRunStatus(run.status) != AgentRunStatus.SUCCEEDED:
            out.append(AgentResultEntry(agent=agent, result=AgentResult.NOT_RUN))
            continue
        worst: Severity | None = None
        for f in posted:
            notes = [(AgentKind(f.agent), Severity(f.severity))] + [
                (AgentKind(n.agent), Severity(n.severity)) for n in (f.also_reported_by or [])
            ]
            for n_agent, n_sev in notes:
                if n_agent == agent and (worst is None or _RANK[n_sev] > _RANK[worst]):
                    worst = n_sev
        out.append(
            AgentResultEntry(agent=agent, result=AgentResult(worst.value) if worst else AgentResult.CLEAN)
        )
    return out


def to_list_item(record: ReviewRecord) -> ReviewListItem:
    return ReviewListItem(
        review_id=record.review_id,
        repository_id=record.repository_id,
        repository_full_name=record.repository_full_name,
        trigger=record.trigger,
        pull_request_number=record.pr_number,
        pull_request_title=record.pr_title,
        head_sha=record.head_sha,
        status=_api_status(record.status),
        check_conclusion=record.check_conclusion,
        summary=record.report.summary if record.report else EMPTY_SUMMARY,
        agent_results=agent_results(record),
        duration_ms=record.duration_ms,
        created_at=record.created_at,
    )


def _finding_key(agent: Any, rule_id: str, path: str, start: int, end: int) -> str:
    a = agent.value if hasattr(agent, "value") else str(agent)
    return f"{a}|{rule_id}|{path}|{start}|{end}"


def _with_decisions(findings: list[Finding], suggestions: list[SuggestionRecord]) -> list[Finding]:
    by_key = {_finding_key(s.agent, s.rule_id, s.file_path, s.line_start, s.line_end): s for s in suggestions}
    out: list[Finding] = []
    for f in findings:
        k = _finding_key(f.agent, f.rule_id, f.location.file_path, f.location.line_start, f.location.line_end)
        row = by_key.pop(k, None) if f.suggestion is not None else None
        if row is None or f.suggestion is None:
            out.append(f)
            continue
        out.append(
            f.model_copy(
                update={
                    "id": row.finding_id,
                    "suggestion": f.suggestion.model_copy(
                        update={
                            "id": row.suggestion_id,
                            "state": row.state,
                            "commit_sha": row.resolution_commit_sha,
                            "rejection_reason": row.rejection_reason,
                        }
                    ),
                }
            )
        )
    return out


def to_detail(record: ReviewRecord, suggestions: list[SuggestionRecord]) -> ReviewDetail:
    is_running = record.status in ("queued", "running")
    report = record.report or CombinedReport(
        review_id=record.review_id,
        status=_api_status(record.status),
        summary=EMPTY_SUMMARY,
        findings=[],
        agent_runs=(record.agent_progress or []) if is_running else [],
    )
    return ReviewDetail(
        review_id=record.review_id,
        status=_api_status(record.status),
        repository_full_name=record.repository_full_name,
        pull_request_number=record.pr_number,
        head_sha=record.head_sha,
        confidence_threshold=record.confidence_threshold,
        summary=report.summary,
        findings=_with_decisions(report.findings, suggestions),
        agent_runs=report.agent_runs,
        skipped_files=report.skipped_files,
        coverage=report.coverage,
        duration_ms=report.duration_ms,
        completed_at=report.completed_at,
        repository_id=record.repository_id,
        trigger=record.trigger,
        pull_request_title=record.pr_title,
        head_ref=record.head_ref,
        base_ref=record.base_ref,
        check_conclusion=record.check_conclusion,
        agent_results=agent_results(record),
        created_at=record.created_at,
        started_at=record.started_at,
    )


def create_gateway_routers(
    *,
    stores: Any,
    authenticator: Authenticator,
    github: GitHubClient,
    orchestrator: OrchestratorClientLike,
    logger: Logger,
    step_up: StepUpPolicy,
    version: str = "1.0.0",
    database_probe: Callable[[], Awaitable[None]] | None = None,
    github_link: tuple[HttpGitHubUserClient, InstallationSync] | None = None,
    publisher: ReviewPublisher | None = None,
    file_content_max_bytes: int = 36_000,
    dashboard_url: str | None = None,
    rate_limits: GatewayRateLimits | None = None,
) -> tuple[APIRouter, APIRouter]:
    public_router = APIRouter()

    @public_router.get("/healthz")
    async def healthz() -> JSONResponse:
        try:
            orch_health = await orchestrator.health()
            orch_status = str(
                orch_health.status.value if hasattr(orch_health.status, "value") else orch_health.status
            )
        except Exception:
            orch_status = "unavailable"
        deps: dict[str, str] = {"orchestrator": orch_status}
        if database_probe is not None:
            deps["database"] = await check_dependency(database_probe)
        status: Any = "ok" if all(v == "ok" for v in deps.values()) else "degraded"
        body = GatewayHealth(status=status, version=version, dependencies=deps)
        return JSONResponse(status_code=200, content=body.to_wire())

    async def current_principal(request: Request) -> Principal:
        if rate_limits is not None:
            client_ip = request.headers.get("x-forwarded-for") or (
                request.client.host if request.client else "unknown"
            )
            try:
                principal = await authenticator.authenticate(request)
            except HttpError as exc:
                if exc.status == 401:
                    rate_limits.failed_auth.check(client_ip)
                raise
            rate_limits.user.check(str(principal.user_id))
            if request.method in ("POST", "PUT", "PATCH", "DELETE"):
                rate_limits.write.check(str(principal.user_id))
            return principal
        return await authenticator.authenticate(request)

    v1 = APIRouter(prefix="/v1")

    def _req_meta(request: Request) -> tuple[str | None, str | None]:
        ip = request.headers.get("x-forwarded-for") or (request.client.host if request.client else None)
        return ip, request.headers.get("user-agent")

    async def _assert_org_admin(user_id: UUID, organization_id: UUID) -> None:
        user = await stores.find_by_id(user_id)
        role = next(
            (m.role for m in (user.memberships if user else []) if m.organization_id == organization_id), None
        )
        if role != OrgRole.ADMIN:
            raise HttpError(403, "admin_required", "Only an organization admin can change this")

    @v1.get("/me")
    async def get_me(principal: Principal = Depends(current_principal)) -> JSONResponse:
        user = await stores.find_by_id(principal.user_id)
        if user is None:
            raise unauthorized("invalid_credentials", "The supplied credentials are not valid")
        body = CurrentUser(
            user_id=user.user_id,
            github_login=user.github_login,
            email=user.email,
            name=user.name,
            avatar_url=user.avatar_url,
            providers=principal.providers,
            organizations=[
                OrganizationMembership(
                    organization_id=m.organization_id, display_name=m.display_name, role=m.role
                )
                for m in user.memberships
            ],
        )
        return JSONResponse(status_code=200, content=body.to_wire())

    @v1.get("/me/sessions")
    async def list_sessions(principal: Principal = Depends(current_principal)) -> JSONResponse:
        rows = await stores.list_for_user(principal.user_id)
        body = SessionList(
            items=[
                Session(
                    session_id=s.session_id,
                    created_at=s.created_at,
                    last_active_at=s.last_active_at,
                    user_agent=s.user_agent,
                    ip=s.ip,
                    current=(s.session_id == principal.session_id),
                )
                for s in rows
            ]
        )
        return JSONResponse(status_code=200, content=body.to_wire())

    @v1.delete("/me/sessions/{session_id}")
    async def revoke_session(
        session_id: UUID, request: Request, principal: Principal = Depends(current_principal)
    ) -> Response:
        if session_id == principal.session_id:
            raise HttpError(409, "current_session", "This is the device you are using; sign out instead")
        assert_step_up(principal, step_up)
        if not await stores.revoke(principal.user_id, session_id):
            raise not_found("session_not_found", "No such session of yours")
        ip, ua = _req_meta(request)
        await stores.record_audit(
            organization_id=principal.organization_id,
            action=AuditAction.SESSION_REVOKED,
            user_id=principal.user_id,
            target_type=AuditTargetType.SESSION,
            target_id=str(session_id),
            ip=ip,
            user_agent=ua,
        )
        return Response(status_code=204)

    health_cache: dict[str, Any] = {}

    @v1.get("/agents/health")
    async def agents_health(principal: Principal = Depends(current_principal)) -> JSONResponse:
        now = time.monotonic()
        cached = health_cache.get("entry")
        if cached and (now - cached[0]) < 15.0:
            return JSONResponse(status_code=200, content=cached[1].to_wire())
        try:
            snap = await orchestrator.agents_health()
            body = AgentsHealth(
                checked_at=snap.checked_at,
                agents=[
                    AgentsHealthItem(
                        agent=e.agent,
                        status=(
                            AgentHealthViewStatus.ASLEEP
                            if e.asleep
                            else AgentHealthViewStatus(
                                str(e.status.value if hasattr(e.status, "value") else e.status)
                            )
                        ),
                        latency_ms=e.latency_ms,
                    )
                    for e in snap.agents
                ],
            )
        except Exception as exc:
            logger.warn("agent health unavailable", {"error": str(exc)})
            body = AgentsHealth(
                agents=[AgentsHealthItem(agent=a, status=AgentHealthViewStatus.UNKNOWN) for a in ALL_AGENTS]
            )
        health_cache["entry"] = (now, body)
        return JSONResponse(status_code=200, content=body.to_wire())

    @v1.post("/github/link")
    async def link_github(
        body: GithubLinkRequest, request: Request, principal: Principal = Depends(current_principal)
    ) -> JSONResponse:
        assert_step_up(principal, step_up)
        if github_link is None:
            raise HttpError(
                503, "github_link_unconfigured", "Connecting GitHub is not configured on this server"
            )
        gh_users, inst_sync = github_link
        try:
            tokens = await gh_users.exchange_code(body.code)
        except Exception as exc:
            raise bad_request(
                "github_code_invalid", "That GitHub authorization expired or was already used"
            ) from exc
        try:
            gh_uid, gh_login = await gh_users.get_user(tokens.access_token)
        except Exception as exc:
            raise bad_gateway("github_unavailable", "GitHub did not answer; try again in a moment") from exc
        try:
            await stores.link_github(principal.user_id, github_user_id=gh_uid, login=gh_login)
        except GithubAccountTakenError as exc:
            raise HttpError(
                409, "github_account_taken", "This GitHub account is linked to another Code Sentinel user"
            ) from exc
        await inst_sync.store_tokens(principal.user_id, tokens)
        synced = await inst_sync.sync_for_user(principal.user_id)
        ip, ua = _req_meta(request)
        for org_id in {s.organization_id for s in synced}:
            await stores.record_audit(
                organization_id=org_id,
                action=AuditAction.GITHUB_LINKED,
                user_id=principal.user_id,
                target_type=AuditTargetType.USER,
                target_id=str(principal.user_id),
                ip=ip,
                user_agent=ua,
                metadata={"githubLogin": gh_login, "installations": len(synced)},
            )
        res = GithubLinkResult(
            github_login=gh_login,
            installations=[
                WireInstallationSummary(
                    organization_id=s.organization_id,
                    account_login=s.account_login,
                    account_type=s.account_type,
                    repository_count=s.repository_count,
                )
                for s in synced
            ],
        )
        return JSONResponse(status_code=200, content=res.to_wire())

    @v1.post("/installations/sync")
    async def sync_installations(
        request: Request, principal: Principal = Depends(current_principal)
    ) -> JSONResponse:
        assert_step_up(principal, step_up)
        if github_link is None:
            raise HttpError(
                503, "github_link_unconfigured", "Connecting GitHub is not configured on this server"
            )
        _, inst_sync = github_link
        user = await stores.find_by_id(principal.user_id)
        if user is None or not user.github_login:
            raise HttpError(409, "github_not_linked", "Connect GitHub first, then sync again")
        try:
            synced = await inst_sync.sync_for_user(principal.user_id)
        except GithubNotLinkedError as exc:
            raise HttpError(409, "github_not_linked", "Connect GitHub first, then sync again") from exc
        except Exception as exc:
            raise bad_gateway("github_unavailable", "GitHub did not answer; try again in a moment") from exc
        ip, ua = _req_meta(request)
        for org_id in {s.organization_id for s in synced}:
            await stores.record_audit(
                organization_id=org_id,
                action=AuditAction.INSTALLATIONS_SYNCED,
                user_id=principal.user_id,
                target_type=AuditTargetType.USER,
                target_id=str(principal.user_id),
                ip=ip,
                user_agent=ua,
                metadata={"githubLogin": user.github_login, "installations": len(synced)},
            )
        res = GithubLinkResult(
            github_login=user.github_login,
            installations=[
                WireInstallationSummary(
                    organization_id=s.organization_id,
                    account_login=s.account_login,
                    account_type=s.account_type,
                    repository_count=s.repository_count,
                )
                for s in synced
            ],
        )
        return JSONResponse(status_code=200, content=res.to_wire())

    @v1.get("/installations")
    async def list_installations(principal: Principal = Depends(current_principal)) -> JSONResponse:
        items = await stores.list_installations_for_user(principal.user_id)
        body = InstallationListResponse(
            items=[
                WireInstallation(
                    organization_id=i.organization_id,
                    account_login=i.account_login,
                    account_type=i.account_type,
                    suspended=i.suspended,
                    repository_count=i.repository_count,
                )
                for i in items
            ]
        )
        return JSONResponse(status_code=200, content=body.to_wire())

    @v1.get("/repositories")
    async def list_repositories(
        enabled_only: bool = Query(default=False, alias="enabledOnly"),
        principal: Principal = Depends(current_principal),
    ) -> JSONResponse:
        scope = scope_of(principal)
        all_repos = await stores.list_for_organization(scope)
        filtered = [r for r in all_repos if (not enabled_only or r.review_enabled)]
        body = RepositoryListResponse(
            items=[
                Repository(
                    repository_id=r.repository_id,
                    full_name=r.full_name,
                    default_branch=r.default_branch,
                    primary_language=r.primary_language,
                    is_private=r.is_private,
                    review_enabled=r.review_enabled,
                )
                for r in filtered
            ]
        )
        return JSONResponse(status_code=200, content=body.to_wire())

    async def _load_repo_inputs(principal: Principal, repository_id: UUID):
        scope = scope_of(principal)
        inputs = await stores.get_config_inputs(repository_id)
        if inputs is None or inputs.organization_id != scope.organization_id:
            raise not_found("repository_not_found", "No such repository in this organization")
        if scope.repository_ids is not None and repository_id not in scope.repository_ids:
            raise not_found("repository_not_found", "No such repository in this organization")
        return inputs

    @v1.get("/repositories/{repository_id}/config")
    async def get_repository_config(
        repository_id: UUID, principal: Principal = Depends(current_principal)
    ) -> JSONResponse:
        inputs = await _load_repo_inputs(principal, repository_id)
        return JSONResponse(status_code=200, content=to_repository_config(inputs).to_wire())

    @v1.put("/repositories/{repository_id}/config")
    async def update_repository_config(
        repository_id: UUID,
        body: RepositoryConfigUpdate,
        request: Request,
        principal: Principal = Depends(current_principal),
    ) -> JSONResponse:
        inputs = await _load_repo_inputs(principal, repository_id)
        await _assert_org_admin(principal.user_id, inputs.organization_id)
        assert_step_up(principal, step_up)
        if not resolve_effective_config(apply_repository_config_update(inputs, body)).enabled_agents:
            raise bad_request(
                "no_agents_enabled", "At least one agent must stay on; switch reviews off instead"
            )
        await stores.update_config(repository_id, body, principal.user_id)
        changed = sorted(body.model_fields_set)
        action = (
            AuditAction.REPOSITORY_REVIEWS_TOGGLED
            if changed == ["review_enabled"]
            else AuditAction.REPOSITORY_CONFIG_UPDATED
        )
        ip, ua = _req_meta(request)
        await stores.record_audit(
            organization_id=inputs.organization_id,
            action=action,
            user_id=principal.user_id,
            target_type=AuditTargetType.REPOSITORY,
            target_id=str(repository_id),
            ip=ip,
            user_agent=ua,
            metadata={"changed": changed},
        )
        updated = await stores.get_config_inputs(repository_id)
        assert updated is not None
        return JSONResponse(status_code=200, content=to_repository_config(updated).to_wire())

    @v1.get("/repositories/{repository_id}/pulls")
    async def list_repository_pulls(
        repository_id: UUID, principal: Principal = Depends(current_principal)
    ) -> JSONResponse:
        scope = scope_of(principal)
        repo = await stores.find_for_organization(scope, repository_id)
        if repo is None:
            raise not_found("repository_not_found", "No such repository in this organization")
        owner, name = (repo.full_name.split("/", 1) + [""])[:2]
        ref = RepositoryRef(owner=owner, repo=name, installation_id=repo.github_installation_number)
        try:
            pulls = await github.list_open_pull_requests(ref, _OPEN_PULLS_LIMIT)
        except Exception as exc:
            raise bad_gateway("github_unavailable", "GitHub did not answer; try again in a moment") from exc
        cfg = await stores.get_effective_config(repo.repository_id)
        latest_rows, _ = await stores.list_reviews(
            scope, repository_id=repo.repository_id, latest=True, limit=100, offset=0
        )
        by_num = {r.pr_number: r for r in latest_rows}
        items = [
            PullRequestListItem(
                number=p.number,
                title=p.title,
                author=p.author,
                head_sha=p.head_sha,
                head_ref=p.head_ref,
                base_ref=p.base_ref,
                draft=p.draft,
                updated_at=datetime.fromisoformat(p.updated_at.replace("Z", "+00:00")),
                html_url=p.html_url,  # type: ignore[arg-type]
                reviewable=matches_review_branches(p.base_ref, cfg.review_branches) if cfg else False,
                latest_review=to_list_item(by_num[p.number]) if p.number in by_num else None,
            )
            for p in pulls
        ]
        return JSONResponse(status_code=200, content=PullRequestListResponse(items=items).to_wire())

    @v1.get("/repositories/{repository_id}/branches")
    async def list_repository_branches(
        repository_id: UUID, principal: Principal = Depends(current_principal)
    ) -> JSONResponse:
        repo = await stores.find_for_organization(scope_of(principal), repository_id)
        if repo is None:
            raise not_found("repository_not_found", "No such repository in this organization")
        owner, name = (repo.full_name.split("/", 1) + [""])[:2]
        ref = RepositoryRef(owner=owner, repo=name, installation_id=repo.github_installation_number)
        try:
            names = await github.list_branches(ref, _BRANCHES_LIMIT + 1)
        except Exception as exc:
            raise bad_gateway("github_unavailable", "GitHub did not answer; try again in a moment") from exc
        body = BranchListResponse(
            items=sorted(names[:_BRANCHES_LIMIT]),
            truncated=len(names) > _BRANCHES_LIMIT,
        )
        return JSONResponse(status_code=200, content=body.to_wire())

    @v1.get("/organizations/{organization_id}/review-defaults")
    async def get_review_defaults(
        organization_id: UUID, principal: Principal = Depends(current_principal)
    ) -> JSONResponse:
        user = await stores.find_by_id(principal.user_id)
        if not user or not any(m.organization_id == organization_id for m in user.memberships):
            raise not_found("organization_not_found", "No such organization")
        defaults = await stores.get_review_defaults(organization_id)
        if defaults is None:
            raise not_found("organization_not_found", "No such organization")
        return JSONResponse(status_code=200, content=to_review_defaults(organization_id, defaults).to_wire())

    @v1.put("/organizations/{organization_id}/review-defaults")
    async def update_review_defaults(
        organization_id: UUID,
        body: ReviewDefaultsUpdate,
        request: Request,
        principal: Principal = Depends(current_principal),
    ) -> JSONResponse:
        user = await stores.find_by_id(principal.user_id)
        if not user or not any(m.organization_id == organization_id for m in user.memberships):
            raise not_found("organization_not_found", "No such organization")
        defaults = await stores.get_review_defaults(organization_id)
        if defaults is None:
            raise not_found("organization_not_found", "No such organization")
        await _assert_org_admin(principal.user_id, organization_id)
        assert_step_up(principal, step_up)
        nxt = apply_review_defaults_update(defaults, body)
        settings = resolve_agent_settings(use_org_defaults=True, repository_modes={}, organization=nxt)
        if all(s.mode == "off" for s in settings):
            raise bad_request("no_agents_enabled", "At least one agent must stay on")
        await stores.update_review_defaults(organization_id, body, principal.user_id)
        ip, ua = _req_meta(request)
        await stores.record_audit(
            organization_id=organization_id,
            action=AuditAction.REVIEW_DEFAULTS_UPDATED,
            user_id=principal.user_id,
            target_type=AuditTargetType.ORGANIZATION,
            target_id=str(organization_id),
            ip=ip,
            user_agent=ua,
            metadata={"changed": sorted(body.model_fields_set)},
        )
        updated = await stores.get_review_defaults(organization_id)
        assert updated is not None
        return JSONResponse(status_code=200, content=to_review_defaults(organization_id, updated).to_wire())

    @v1.get("/organizations/{organization_id}/audit-events")
    async def list_audit_events(
        organization_id: UUID,
        before: datetime | None = Query(default=None),
        limit: int = Query(default=50, ge=1, le=100),
        principal: Principal = Depends(current_principal),
    ) -> JSONResponse:
        user = await stores.find_by_id(principal.user_id)
        if not user or not any(m.organization_id == organization_id for m in user.memberships):
            raise not_found("organization_not_found", "No such organization")
        await _assert_org_admin(principal.user_id, organization_id)
        rows = await stores.list_audit_for_organization(organization_id, limit=limit + 1, before=before)
        items = rows[:limit]
        next_before = items[-1].created_at if len(rows) > limit and items else None
        return JSONResponse(
            status_code=200, content=AuditEventList(items=items, next_before=next_before).to_wire()
        )

    @v1.get("/reviews")
    async def list_reviews(
        repository_id: UUID | None = Query(default=None, alias="repositoryId"),
        status: str | None = Query(default=None),
        latest: bool = Query(default=False),
        limit: int = Query(default=25, ge=1, le=100),
        offset: int = Query(default=0, ge=0),
        principal: Principal = Depends(current_principal),
    ) -> JSONResponse:
        statuses = [ReviewStatus(s) for s in status.split(",") if s] if status else None
        rows, total = await stores.list_reviews(
            scope_of(principal),
            repository_id=repository_id,
            status=statuses,
            latest=latest,
            limit=limit,
            offset=offset,
        )
        body = ReviewListResponse(
            items=[to_list_item(r) for r in rows],
            page_info=PageInfo(total=total, limit=limit, offset=offset),
        )
        return JSONResponse(status_code=200, content=body.to_wire())

    @v1.get("/reviews/{review_id}")
    async def get_review(review_id: UUID, principal: Principal = Depends(current_principal)) -> JSONResponse:
        record = await stores.get_review(scope_of(principal), review_id)
        if record is None:
            raise not_found("review_not_found", "No such review in this organization")
        sugs = await stores.suggestions_for_review(record.review_id)
        return JSONResponse(status_code=200, content=to_detail(record, sugs).to_wire())

    @v1.post("/reviews")
    async def rerun_review(
        body: PullRequestReviewRequest, request: Request, principal: Principal = Depends(current_principal)
    ) -> JSONResponse:
        repo = await stores.find_for_organization(scope_of(principal), body.repository_id)
        if repo is None:
            raise not_found("repository_not_found", "No such repository in this organization")
        cfg = await stores.get_effective_config(repo.repository_id)
        if not repo.review_enabled or cfg is None or not cfg.enabled_agents:
            raise HttpError(
                409, "repository_disabled", "Reviews are off for this repository, or every agent is off"
            )
        owner, name = (repo.full_name.split("/", 1) + [""])[:2]
        ref = PullRequestRef(
            owner=owner,
            repo=name,
            installation_id=repo.github_installation_number,
            pull_number=body.pull_request_number,
        )
        try:
            pull = await github.get_pull_request(ref)
        except Exception as exc:
            raise bad_gateway("github_unavailable", "GitHub did not answer; try again in a moment") from exc
        if pull is None or pull.state != "open":
            raise not_found("pull_request_not_found", "That pull request isn't open on GitHub")
        if not matches_review_branches(pull.base_ref, cfg.review_branches):
            raise HttpError(
                409,
                "branch_ignored",
                f"Pull requests into {pull.base_ref} aren't reviewed in this repository",
            )
        active = await stores.active_for_pull_request(repo.repository_id, pull.number)
        now = datetime.now(UTC)
        if any((now - r.created_at).total_seconds() < _RERUN_GUARD_S for r in active):
            raise HttpError(409, "review_in_progress", "A review of this pull request just started")

        req_id = str(getattr(request.state, "request_id", ""))
        try:
            outcome, job = await start_pull_request_review(
                stores=stores,
                github=github,
                orchestrator=orchestrator,
                publisher=publisher,
                file_content_max_bytes=file_content_max_bytes,
                repository=repo,
                config=cfg,
                ref=ref,
                pr_number=pull.number,
                pr_title=pull.title,
                head_sha=pull.head_sha,
                base_sha=pull.base_sha,
                head_ref=pull.head_ref,
                base_ref=pull.base_ref,
                trigger=ReviewTrigger.DASHBOARD_MANUAL,
                triggered_by_user_id=principal.user_id,
                idempotency_key=f"rerun-{uuid4()}",
                request_id=req_id,
            )
        except OrchestratorCallError as exc:
            raise bad_gateway("orchestrator_unavailable", "The review could not be started") from exc
        if outcome == "no_reviewable_files" or job is None:
            raise unprocessable(
                "no_reviewable_files", "Every changed file is skipped, so there's nothing to review"
            )
        ip, ua = _req_meta(request)
        await stores.record_audit(
            organization_id=repo.organization_id,
            action=AuditAction.REVIEW_RERUN,
            user_id=principal.user_id,
            target_type=AuditTargetType.REVIEW,
            target_id=str(job.review_id),
            ip=ip,
            user_agent=ua,
            metadata={"repository": repo.full_name, "pullRequestNumber": pull.number},
        )
        res = ReviewAccepted(
            review_id=job.review_id,
            status="running" if str(job.status) == "running" else "queued",
        )
        return JSONResponse(status_code=202, content=res.to_wire())

    @v1.post("/findings/{finding_id}/suggestion/accept")
    async def accept_suggestion(
        finding_id: UUID, request: Request, principal: Principal = Depends(current_principal)
    ) -> JSONResponse:
        scope = scope_of(principal)
        sug = await stores.find_suggestion_by_finding(scope, finding_id)
        if sug is None:
            raise not_found("finding_not_found", "No such finding with a fix in this organization")
        if sug.state != "proposed":
            raise HttpError(
                409, "suggestion_decided", "This fix was already accepted, dismissed, or superseded"
            )
        assert_step_up(principal, step_up)
        repo = await stores.find_for_organization(scope, sug.repository_id)
        if repo is None or sug.pr_number is None:
            raise HttpError(409, "pull_request_closed", "This fix has no open pull request to commit to")
        owner, name = (repo.full_name.split("/", 1) + [""])[:2]
        ref = PullRequestRef(
            owner=owner, repo=name, installation_id=repo.github_installation_number, pull_number=sug.pr_number
        )
        try:
            pull = await github.get_pull_request(ref)
            if pull is None:
                raise HttpError(409, "pull_request_closed", "The pull request no longer exists")
            res = await commit_suggestion(
                github, ref=ref, repository_full_name=repo.full_name, pull=pull, suggestion=sug
            )
        except HttpError:
            raise
        except Exception as exc:
            raise bad_gateway("github_unavailable", "GitHub did not answer; try again in a moment") from exc
        if not res.ok or not res.commit_sha:
            raise HttpError(409, res.code or "conflict", res.message or "Could not commit fix")
        at = datetime.now(UTC)
        if not await stores.accept_suggestion(
            sug.suggestion_id, user_id=principal.user_id, commit_sha=res.commit_sha, at=at
        ):
            raise HttpError(409, "suggestion_decided", "This fix was already decided")
        ip, ua = _req_meta(request)
        await stores.record_audit(
            organization_id=repo.organization_id,
            action=AuditAction.FIX_ACCEPTED,
            user_id=principal.user_id,
            target_type=AuditTargetType.SUGGESTION,
            target_id=str(sug.suggestion_id),
            ip=ip,
            user_agent=ua,
            metadata={"repository": repo.full_name, "commitSha": res.commit_sha},
        )
        body = SuggestionDecision(
            finding_id=sug.finding_id,
            suggestion_id=sug.suggestion_id,
            state="accepted",
            commit_sha=res.commit_sha,
            resolved_at=at,
        )
        return JSONResponse(status_code=200, content=body.to_wire())

    @v1.post("/reviews/{review_id}/apply-all-fixes")
    async def apply_all_route(
        review_id: UUID, request: Request, principal: Principal = Depends(current_principal)
    ) -> JSONResponse:
        scope = scope_of(principal)
        review = await stores.get_review(scope, review_id)
        if review is None:
            raise not_found("review_not_found", "No such review in this organization")
        assert_step_up(principal, step_up)
        repo = await stores.find_for_organization(scope, review.repository_id)
        if repo is None:
            raise HttpError(409, "pull_request_closed", "This review's repository is no longer connected")
        try:
            outcome = await apply_all_fixes(
                stores=stores,
                github=github,
                review=review,
                repository=repo,
                user_id=principal.user_id,
                requested_by="a member on the Code Sentinel dashboard",
                dashboard_url=dashboard_url,
            )
        except Exception as exc:
            raise bad_gateway("github_unavailable", "GitHub did not answer; try again in a moment") from exc
        if not outcome.ok or not outcome.commit_sha or outcome.applied is None:
            raise HttpError(409, outcome.code or "conflict", outcome.message or "Could not apply fixes")
        ai_count = sum(1 for f in outcome.applied if f.kind == "ai_suggested")
        ip, ua = _req_meta(request)
        await stores.record_audit(
            organization_id=repo.organization_id,
            action=AuditAction.FIXES_APPLIED,
            user_id=principal.user_id,
            target_type=AuditTargetType.REVIEW,
            target_id=str(review.review_id),
            ip=ip,
            user_agent=ua,
            metadata={
                "repository": repo.full_name,
                "commitSha": outcome.commit_sha,
                "applied": len(outcome.applied),
            },
        )
        body = ApplyAllFixesResult(
            review_id=review.review_id,
            commit_sha=outcome.commit_sha,
            applied=len(outcome.applied),
            ai_applied=ai_count,
            skipped=outcome.skipped_count,
        )
        return JSONResponse(status_code=200, content=body.to_wire())

    @v1.post("/findings/{finding_id}/suggestion/reject")
    async def reject_suggestion(
        finding_id: UUID,
        body: RejectSuggestionRequest,
        request: Request,
        principal: Principal = Depends(current_principal),
    ) -> JSONResponse:
        scope = scope_of(principal)
        sug = await stores.find_suggestion_by_finding(scope, finding_id)
        if sug is None:
            raise not_found("finding_not_found", "No such finding with a fix in this organization")
        at = datetime.now(UTC)
        if not await stores.reject_suggestion(
            sug.suggestion_id,
            user_id=principal.user_id,
            reason=body.reason,
            comment=body.comment,
            at=at,
        ):
            raise HttpError(
                409, "suggestion_decided", "This fix was already accepted, dismissed, or superseded"
            )
        ip, ua = _req_meta(request)
        await stores.record_audit(
            organization_id=scope.organization_id,
            action=AuditAction.FIX_REJECTED,
            user_id=principal.user_id,
            target_type=AuditTargetType.SUGGESTION,
            target_id=str(sug.suggestion_id),
            ip=ip,
            user_agent=ua,
            metadata={"kind": sug.kind.value, **({"reason": body.reason.value} if body.reason else {})},
        )
        res = SuggestionDecision(
            finding_id=sug.finding_id,
            suggestion_id=sug.suggestion_id,
            state="rejected",
            resolved_at=at,
        )
        return JSONResponse(status_code=200, content=res.to_wire())

    return public_router, v1
