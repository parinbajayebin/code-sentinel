from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from cs_contracts import (
    AuditAction,
    AuditTargetType,
    ChangedFile,
    ChangeType,
    Language,
    ReviewJob,
    ReviewJobPullRequest,
    ReviewJobRequest,
    ReviewTrigger,
    SkippedFile,
    SkipReason,
    WebhookAccepted,
    WebhookAction,
)
from cs_service_kit import Logger, bad_gateway, bad_request, unauthorized

from .effective_config import EffectiveRepositoryConfig
from .github_client import GitHubClient, PullRequestFile, PullRequestRef, SyncedRepository
from .github_ops import APPLY_ALL_ACTION, ReviewPublisher, apply_all_fixes
from .orchestrator_client import OrchestratorCallError, OrchestratorClientLike
from .rate_limits import GatewayRateLimits
from .stores import InstallationAccount, RepositoryRecord

SIGNATURE_HEADER = "x-hub-signature-256"
_SIG_PREFIX = "sha256="

_LANGUAGES: dict[str, Language] = {
    "js": Language.JAVASCRIPT,
    "mjs": Language.JAVASCRIPT,
    "cjs": Language.JAVASCRIPT,
    "jsx": Language.JAVASCRIPT,
    "ts": Language.TYPESCRIPT,
    "mts": Language.TYPESCRIPT,
    "cts": Language.TYPESCRIPT,
    "tsx": Language.TYPESCRIPT,
    "py": Language.PYTHON,
}
_BINARY_EXT = frozenset(
    {
        "png",
        "jpg",
        "jpeg",
        "gif",
        "ico",
        "pdf",
        "zip",
        "gz",
        "woff",
        "woff2",
        "ttf",
        "eot",
        "mp4",
        "webp",
        "svgz",
        "jar",
        "class",
        "exe",
        "dll",
        "so",
        "wasm",
    }
)
_LOCKFILES = frozenset(
    {
        "package-lock.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        "npm-shrinkwrap.json",
        "poetry.lock",
        "Pipfile.lock",
        "Cargo.lock",
        "go.sum",
        "composer.lock",
        "Gemfile.lock",
    }
)
_GENERATED_SUFFIXES = (".min.js", ".min.css", ".map", ".snap")
_GENERATED_DIRS = frozenset({"node_modules", "vendor", "dist", "build", "__generated__", "generated"})
_CHANGE_TYPES: dict[str, ChangeType] = {
    "added": ChangeType.ADDED,
    "copied": ChangeType.ADDED,
    "modified": ChangeType.MODIFIED,
    "changed": ChangeType.MODIFIED,
    "renamed": ChangeType.RENAMED,
}
_REVIEW_ACTIONS = frozenset({"opened", "synchronize", "reopened"})


def verify_github_signature(raw_body: bytes, signature_header: str | None, secret: str) -> bool:
    if not signature_header or not signature_header.startswith(_SIG_PREFIX):
        return False
    digest = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    expected = f"{_SIG_PREFIX}{digest}".encode()
    received = signature_header.encode("utf-8")
    return len(received) == len(expected) and hmac.compare_digest(received, expected)


def language_for_path(path: str) -> Language:
    ext = Path(path).suffix.lstrip(".").lower()
    return _LANGUAGES.get(ext, Language.UNKNOWN)


def _is_generated(path: str) -> bool:
    parts = path.split("/")
    name = parts[-1] if parts else ""
    return (
        name in _LOCKFILES
        or any(name.endswith(sfx) for sfx in _GENERATED_SUFFIXES)
        or any(seg in _GENERATED_DIRS for seg in parts[:-1])
    )


def filter_pull_request_files(pr_files: list[PullRequestFile]) -> tuple[list[ChangedFile], list[SkippedFile]]:
    files: list[ChangedFile] = []
    skipped: list[SkippedFile] = []
    for pf in pr_files:
        ct = _CHANGE_TYPES.get(pf.status)
        if ct is None or (ct == ChangeType.RENAMED and pf.patch is None):
            continue
        if _is_generated(pf.filename):
            skipped.append(SkippedFile(path=pf.filename, reason=SkipReason.GENERATED_FILE))
        elif pf.patch is None:
            ext = Path(pf.filename).suffix.lstrip(".").lower()
            skipped.append(
                SkippedFile(
                    path=pf.filename,
                    reason=SkipReason.BINARY if ext in _BINARY_EXT else SkipReason.TOO_LARGE,
                )
            )
        else:
            files.append(
                ChangedFile(
                    path=pf.filename,
                    language=language_for_path(pf.filename),
                    change_type=ct,
                    previous_path=pf.previous_filename if ct == ChangeType.RENAMED else None,
                    patch=pf.patch,
                )
            )
    return files, skipped


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    out: list[str] = ["^"]
    i = 0
    n = len(pattern)
    while i < n:
        if pattern[i : i + 2] == "**":
            if i + 2 < n and pattern[i + 2] == "/":
                out.append("(?:.+/)?")
                i += 3
            else:
                out.append(".*")
                i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    out.append("$")
    return re.compile("".join(out))


def matches_review_branches(branch: str, patterns: list[str]) -> bool:
    return any(_glob_to_regex(pat).match(branch) for pat in patterns)


async def _attach_file_contents(
    github: GitHubClient,
    ref: PullRequestRef,
    head_sha: str,
    files: list[ChangedFile],
    max_bytes: int,
) -> list[ChangedFile]:
    if max_bytes <= 0:
        return files

    async def _one(f: ChangedFile) -> ChangedFile:
        try:
            fetched = await github.get_file_content(ref, path=f.path, git_ref=head_sha)
        except Exception:
            return f
        if fetched is None:
            return f
        _, text = fetched
        if len(text.encode("utf-8")) > max_bytes:
            return f
        return f.model_copy(update={"content": text})

    return list(await asyncio.gather(*(_one(f) for f in files)))


async def start_pull_request_review(
    *,
    stores: Any,
    github: GitHubClient,
    orchestrator: OrchestratorClientLike,
    publisher: ReviewPublisher | None,
    file_content_max_bytes: int,
    repository: RepositoryRecord,
    config: EffectiveRepositoryConfig,
    ref: PullRequestRef,
    pr_number: int,
    pr_title: str,
    head_sha: str,
    base_sha: str | None,
    head_ref: str,
    base_ref: str,
    trigger: ReviewTrigger,
    triggered_by_user_id: UUID | None,
    idempotency_key: str,
    request_id: str,
) -> tuple[str, ReviewJob | None]:
    pr_files = await github.list_pull_request_files(ref)
    files, skipped = filter_pull_request_files(pr_files)
    if not files:
        if publisher is not None:
            asyncio.create_task(
                publisher.nothing_to_review(
                    ref=ref, head_sha=head_sha, skipped_files=skipped, request_id=request_id
                )
            )
        return "no_reviewable_files", None

    enriched = await _attach_file_contents(github, ref, head_sha, files, file_content_max_bytes)
    job_req = ReviewJobRequest(
        repository_id=repository.repository_id,
        organization_id=repository.organization_id,
        trigger=trigger,
        triggered_by_user_id=triggered_by_user_id,
        pull_request=ReviewJobPullRequest(
            number=pr_number, title=pr_title, head_ref=head_ref, base_ref=base_ref
        ),
        head_sha=head_sha,
        base_sha=base_sha,
        files=enriched,
        skipped_files=skipped or None,
        enabled_agents=config.enabled_agents,
        confidence_threshold=config.confidence_threshold,
        agent_timeout_ms=config.agent_timeout_ms,
    )
    job, created = await orchestrator.create_review_job(
        job_req, idempotency_key=idempotency_key, request_id=request_id
    )
    if not created:
        return "duplicate_ignored", job

    await stores.record_started(
        job=job,
        repository=repository,
        trigger=trigger,
        head_sha=head_sha,
        confidence_threshold=config.confidence_threshold,
        pr_number=pr_number,
        pr_title=pr_title,
        head_ref=head_ref,
        base_ref=base_ref,
    )
    if publisher is not None:
        asyncio.create_task(
            publisher.follow(
                ref=ref,
                head_sha=head_sha,
                job_id=job.job_id,
                review_id=job.review_id,
                request_id=request_id,
                threshold=config.confidence_threshold,
                blocking_agents=config.blocking_agents,
                post_inline_comments=config.post_inline_comments,
            )
        )
    return "review_started", job


def create_webhook_router(
    *,
    secret: str,
    stores: Any,
    github: GitHubClient,
    orchestrator: OrchestratorClientLike,
    logger: Logger,
    publisher: ReviewPublisher | None = None,
    file_content_max_bytes: int = 36_000,
    dashboard_url: str | None = None,
    rate_limits: GatewayRateLimits | None = None,
) -> APIRouter:
    router = APIRouter()

    @router.post("/webhooks/github")
    async def github_webhook(request: Request) -> JSONResponse:
        raw_body = await request.body()
        if not verify_github_signature(raw_body, request.headers.get(SIGNATURE_HEADER), secret):
            raise unauthorized("invalid_signature", "Webhook signature verification failed")

        event = request.headers.get("x-github-event")
        delivery_id = request.headers.get("x-github-delivery")
        if not event or not delivery_id:
            raise bad_request("missing_header", "X-GitHub-Event and X-GitHub-Delivery are required")

        try:
            payload: Any = json.loads(raw_body.decode("utf-8"))
        except Exception as exc:
            raise bad_request("invalid_payload", "Webhook body is not valid JSON") from exc

        if not isinstance(payload, dict):
            raise bad_request("invalid_payload", "Webhook body must be a JSON object")

        if rate_limits is not None:
            inst_id = (payload.get("installation") or {}).get("id")
            rate_limits.webhook.check(str(inst_id or "global"))

        action = payload.get("action")
        req_id = str(getattr(request.state, "request_id", ""))

        if event in ("installation", "installation_repositories"):
            inst_obj = payload.get("installation") or {}
            gh_inst_id = inst_obj.get("id")
            if not isinstance(gh_inst_id, int):
                raise bad_request("invalid_payload", f"Payload is not a valid {event} event")
            now = datetime.now(UTC)
            if event == "installation" and action == "deleted":
                await stores.mark_uninstalled(gh_inst_id, now)
            elif event == "installation" and action == "suspend":
                await stores.set_suspended(gh_inst_id, now)
            elif event == "installation" and action == "unsuspend":
                await stores.set_suspended(gh_inst_id, None)
            elif event == "installation" and action == "created":
                acc = inst_obj.get("account") or {}
                acct_type: Literal["user", "organization"] = (
                    "organization" if acc.get("type") == "Organization" else "user"
                )
                await stores.upsert_installation(
                    github_installation_id=gh_inst_id,
                    account=InstallationAccount(github_id=int(acc["id"]), login=acc["login"], type=acct_type),
                )
                repos = await github.list_installation_repositories(gh_inst_id)
                await stores.sync_repositories(
                    gh_inst_id,
                    [
                        SyncedRepository(
                            github_repo_id=r.id,
                            full_name=r.full_name,
                            default_branch=r.default_branch,
                            is_private=r.is_private,
                            primary_language=r.language,
                        )
                        for r in repos
                    ],
                    now,
                )
            elif event == "installation_repositories":
                repos = await github.list_installation_repositories(gh_inst_id)
                await stores.sync_repositories(
                    gh_inst_id,
                    [
                        SyncedRepository(
                            github_repo_id=r.id,
                            full_name=r.full_name,
                            default_branch=r.default_branch,
                            is_private=r.is_private,
                            primary_language=r.language,
                        )
                        for r in repos
                    ],
                    now,
                )
            return JSONResponse(
                status_code=202,
                content=WebhookAccepted(accepted=True, action=WebhookAction.INSTALLATION_SYNCED).to_wire(),
            )

        if event == "check_run" and action == "requested_action":
            req_action = payload.get("requested_action") or {}
            if req_action.get("identifier") != APPLY_ALL_ACTION:
                return JSONResponse(
                    status_code=202,
                    content=WebhookAccepted(accepted=True, action=WebhookAction.EVENT_IGNORED).to_wire(),
                )
            check_run_id = (payload.get("check_run") or {}).get("id")
            repo_id = (payload.get("repository") or {}).get("id")
            sender = payload.get("sender") or {}
            review = await stores.find_by_check_run(int(check_run_id)) if check_run_id else None
            repository = await stores.find_by_github_repo_id(int(repo_id)) if repo_id else None
            if review is None or repository is None or review.repository_id != repository.repository_id:
                return JSONResponse(
                    status_code=202,
                    content=WebhookAccepted(accepted=True, action=WebhookAction.EVENT_IGNORED).to_wire(),
                )
            user = await stores.find_by_github_id(int(sender["id"])) if sender.get("id") else None
            uid = (
                user.user_id
                if user and any(m.organization_id == review.organization_id for m in user.memberships)
                else None
            )

            rev = review
            repo = repository

            async def _run_apply_all() -> None:
                outcome = await apply_all_fixes(
                    stores=stores,
                    github=github,
                    review=rev,
                    repository=repo,
                    user_id=uid,
                    requested_by=f"@{sender.get('login', 'github')} (Check Run)",
                    dashboard_url=dashboard_url,
                )
                if outcome.ok:
                    await stores.record_audit(
                        organization_id=rev.organization_id,
                        action=AuditAction.FIXES_APPLIED,
                        user_id=uid,
                        target_type=AuditTargetType.REVIEW,
                        target_id=str(rev.review_id),
                        metadata={"via": "check_run", "commitSha": outcome.commit_sha},
                    )

            asyncio.create_task(_run_apply_all())
            return JSONResponse(
                status_code=202,
                content=WebhookAccepted(
                    accepted=True, review_id=review.review_id, action=WebhookAction.FIXES_APPLYING
                ).to_wire(),
            )

        if event != "pull_request" or action not in _REVIEW_ACTIONS:
            return JSONResponse(
                status_code=202,
                content=WebhookAccepted(accepted=True, action=WebhookAction.EVENT_IGNORED).to_wire(),
            )

        pr = payload.get("pull_request")
        repo = payload.get("repository")
        if not isinstance(pr, dict) or not isinstance(repo, dict):
            raise bad_request("invalid_payload", "Payload is not a valid pull_request event")

        repository = await stores.find_by_github_repo_id(int(repo["id"]))
        if repository is None or not repository.review_enabled:
            return JSONResponse(
                status_code=202,
                content=WebhookAccepted(accepted=True, action=WebhookAction.REPOSITORY_DISABLED).to_wire(),
            )

        config = await stores.get_effective_config(repository.repository_id)
        if config is None or not config.enabled_agents:
            return JSONResponse(
                status_code=202,
                content=WebhookAccepted(accepted=True, action=WebhookAction.REPOSITORY_DISABLED).to_wire(),
            )

        base_ref = str(pr["base"]["ref"])
        if not matches_review_branches(base_ref, config.review_branches):
            return JSONResponse(
                status_code=202,
                content=WebhookAccepted(accepted=True, action=WebhookAction.BRANCH_IGNORED).to_wire(),
            )

        owner, repo_name = (repository.full_name.split("/", 1) + [""])[:2]
        inst_num = (payload.get("installation") or {}).get("id") or repository.github_installation_number
        ref = PullRequestRef(
            owner=owner,
            repo=repo_name,
            installation_id=int(inst_num) if inst_num else None,
            pull_number=int(pr["number"]),
        )
        try:
            outcome, job = await start_pull_request_review(
                stores=stores,
                github=github,
                orchestrator=orchestrator,
                publisher=publisher,
                file_content_max_bytes=file_content_max_bytes,
                repository=repository,
                config=config,
                ref=ref,
                pr_number=int(pr["number"]),
                pr_title=str(pr.get("title") or ""),
                head_sha=str(pr["head"]["sha"]),
                base_sha=str(pr["base"]["sha"]) if pr.get("base", {}).get("sha") else None,
                head_ref=str(pr["head"]["ref"]),
                base_ref=base_ref,
                trigger=ReviewTrigger.GITHUB_PULL_REQUEST,
                triggered_by_user_id=None,
                idempotency_key=delivery_id,
                request_id=req_id,
            )
        except OrchestratorCallError as exc:
            logger.warn("orchestrator call failed on webhook", {"deliveryId": delivery_id, "error": str(exc)})
            raise bad_gateway("orchestrator_unavailable", "The review could not be started") from exc
        except Exception as exc:
            logger.warn("github PR file listing failed", {"deliveryId": delivery_id, "error": str(exc)})
            raise bad_gateway("github_unavailable", "GitHub did not answer") from exc

        if outcome == "no_reviewable_files":
            return JSONResponse(
                status_code=202,
                content=WebhookAccepted(accepted=True, action=WebhookAction.EVENT_IGNORED).to_wire(),
            )
        if outcome == "duplicate_ignored":
            return JSONResponse(
                status_code=202,
                content=WebhookAccepted(
                    accepted=True,
                    review_id=job.review_id if job else None,
                    action=WebhookAction.DUPLICATE_IGNORED,
                ).to_wire(),
            )
        return JSONResponse(
            status_code=202,
            content=WebhookAccepted(
                accepted=True,
                review_id=job.review_id if job else None,
                action=WebhookAction.REVIEW_STARTED,
            ).to_wire(),
        )

    return router
