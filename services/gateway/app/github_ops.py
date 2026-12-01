from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from cs_contracts import (
    AgentKind,
    CombinedReport,
    Finding,
    ReviewJob,
    ReviewJobStatus,
    Severity,
    SkippedFile,
    SuggestionState,
)
from cs_contracts import (
    CheckConclusion as StoredConclusion,
)
from cs_service_kit import Logger

from .github_client import (
    CheckAnnotation,
    CheckRunAction,
    CheckRunOutput,
    GitHubClient,
    PostedReviewComment,
    PullRequestInfo,
    PullRequestRef,
    RepositoryRef,
    ReviewComment,
    github_status,
)
from .orchestrator_client import OrchestratorCallError, OrchestratorClientLike
from .stores import RepositoryRecord, ReviewRecord, SuggestionRecord

CHECK_NAME = "Code-Sentinel"
MAX_REVIEW_COMMENTS = 50
APPLY_ALL_ACTION = "apply_all"
INLINE_AGENTS: frozenset[AgentKind] = frozenset({AgentKind.SECURITY, AgentKind.LOGIC, AgentKind.PERFORMANCE})
FIX_PRIORITY: tuple[AgentKind, ...] = (
    AgentKind.SECURITY,
    AgentKind.LOGIC,
    AgentKind.PERFORMANCE,
    AgentKind.STYLE,
    AgentKind.DOCUMENTATION,
)
STORED_CONCLUSION: dict[str, StoredConclusion] = {
    "success": StoredConclusion.PASS,
    "failure": StoredConclusion.FAIL,
    "neutral": StoredConclusion.NEUTRAL,
}
TERMINAL_STATUSES = {
    ReviewJobStatus.COMPLETED,
    ReviewJobStatus.PARTIAL,
    ReviewJobStatus.FAILED,
    ReviewJobStatus.CANCELLED,
}
SKIP_REASON = {
    "unsupported_language": "unsupported language",
    "too_large": "too large",
    "generated_file": "generated or vendored",
    "binary": "binary",
    "over_budget": "over the review budget",
}


def is_terminal_job(job: ReviewJob) -> bool:
    return ReviewJobStatus(job.status) in TERMINAL_STATUSES


def postable(report: CombinedReport, threshold: float) -> list[Finding]:
    return [f for f in report.findings if f.confidence >= threshold]


def _reporting_agents(finding: Finding) -> list[AgentKind]:
    return [AgentKind(finding.agent), *(AgentKind(n.agent) for n in (finding.also_reported_by or []))]


def _blocking_findings(
    report: CombinedReport, threshold: float, blocking_agents: list[AgentKind]
) -> list[Finding]:
    return [
        f
        for f in postable(report, threshold)
        if Severity(f.severity) == Severity.CRITICAL
        or (
            Severity(f.severity) == Severity.WARNING
            and any(a in blocking_agents for a in _reporting_agents(f))
        )
    ]


def check_run_conclusion(
    job: ReviewJob, threshold: float, blocking_agents: list[AgentKind]
) -> Literal["success", "failure", "neutral"]:
    if job.report is None or ReviewJobStatus(job.status) == ReviewJobStatus.CANCELLED:
        return "neutral"
    if _blocking_findings(job.report, threshold, blocking_agents):
        return "failure"
    return "success" if ReviewJobStatus(job.status) == ReviewJobStatus.COMPLETED else "neutral"


def check_run_output(
    job: ReviewJob,
    threshold: float,
    blocking_agents: list[AgentKind],
    notes: list[str] | None = None,
) -> CheckRunOutput:
    notes_list = notes or []
    if ReviewJobStatus(job.status) == ReviewJobStatus.CANCELLED:
        return CheckRunOutput(
            title="Superseded by a newer commit",
            summary="\n\n".join(["A newer review of this pull request replaced this one.", *notes_list]),
            annotations=[],
        )
    report = job.report
    if report is None:
        reason = job.error.message if job.error else f"The review ended as `{job.status}` without a report."
        return CheckRunOutput(
            title="Review did not complete", summary="\n\n".join([reason, *notes_list]), annotations=[]
        )

    shown = postable(report, threshold)
    counts = {Severity.CRITICAL: 0, Severity.WARNING: 0, Severity.INFO: 0}
    for f in shown:
        counts[Severity(f.severity)] += 1
    parts = [
        f"{counts[Severity.CRITICAL]} critical",
        f"{counts[Severity.WARNING]} warning",
        f"{counts[Severity.INFO]} info",
    ]
    non_zero = [p for p in parts if not p.startswith("0 ")]
    title = " · ".join(non_zero) if non_zero else "No issues found"

    lines = [f"**{title}** · review `{report.status}`", ""]
    if report.coverage:
        c = report.coverage
        lines.append(
            f"Reviewed {c.files_reviewed} of {c.files_total} files · "
            f"{c.changed_lines_reviewed} of {c.changed_lines_total} changed lines"
        )
        lines.append("")
    lines.extend(notes_list)
    annotations = [
        CheckAnnotation(
            path=f.location.file_path,
            start_line=f.location.line_start,
            end_line=f.location.line_end,
            level=(
                "failure"
                if Severity(f.severity) == Severity.CRITICAL
                else "warning"
                if Severity(f.severity) == Severity.WARNING
                else "notice"
            ),
            title=f.title[:255],
            message=f.description[:4000],
        )
        for f in shown
    ]
    return CheckRunOutput(title=title, summary="\n".join(lines).strip()[:60_000], annotations=annotations)


def nothing_to_review_output(skipped_files: list[SkippedFile]) -> CheckRunOutput:
    if skipped_files:
        lines = [
            "Every changed file was skipped, so no agent ran.",
            "",
            "**Skipped files**",
            *(f"- `{f.path}` — {SKIP_REASON.get(str(f.reason), str(f.reason))}" for f in skipped_files),
        ]
    else:
        lines = ["This pull request only removes or renames files, so there are no changed lines to review."]
    return CheckRunOutput(title="Nothing to review", summary="\n".join(lines)[:60_000], annotations=[])


def review_comments(job: ReviewJob, threshold: float) -> list[ReviewComment]:
    if job.report is None:
        return []
    shown = postable(job.report, threshold)
    out: list[ReviewComment] = []
    for f in shown:
        if f.suggestion is None and AgentKind(f.agent) not in INLINE_AGENTS:
            continue
        body_lines = [f"**{f.title}** ({f.agent}, `{f.rule_id}`)", "", f.description]
        if f.suggestion is not None:
            body_lines.extend(["", "```suggestion", f.suggestion.suggested_snippet, "```"])
        out.append(
            ReviewComment(
                path=f.location.file_path,
                line=f.location.line_end,
                start_line=f.location.line_start if f.location.line_start < f.location.line_end else None,
                body="\n".join(body_lines),
            )
        )
        if len(out) >= MAX_REVIEW_COMMENTS:
            break
    return out


def _snippet_lines(snippet: str) -> list[str]:
    s = snippet.replace("\r\n", "\n")
    if s.endswith("\n"):
        s = s[:-1]
    return s.split("\n")


def apply_suggestion_to_text(text: str, fix: SuggestionRecord) -> str | None:
    eol = "\r\n" if "\r\n" in text else "\n"
    file_lines = text.replace("\r\n", "\n").split("\n")
    start = fix.line_start - 1
    current = file_lines[start : fix.line_end]
    original = _snippet_lines(fix.original_snippet)
    if start < 0 or fix.line_end > len(file_lines) or current != original:
        return None
    file_lines[start : fix.line_end] = _snippet_lines(fix.suggested_snippet)
    return eol.join(file_lines)


def match_posted_comments(
    suggestions: list[SuggestionRecord], comments: list[PostedReviewComment]
) -> list[tuple[UUID, int]]:
    unused = list(comments)
    matched: list[tuple[UUID, int]] = []
    for s in suggestions:
        idx = next(
            (
                i
                for i, c in enumerate(unused)
                if c.path == s.file_path and c.line == s.line_end and (c.start_line or c.line) == s.line_start
            ),
            None,
        )
        if idx is not None:
            matched.append((s.suggestion_id, unused[idx].id))
            unused.pop(idx)
    return matched


@dataclass(frozen=True)
class CommitResult:
    ok: bool
    commit_sha: str | None = None
    code: str | None = None
    message: str | None = None
    applied: list[SuggestionRecord] | None = None
    skipped_count: int = 0


async def commit_suggestion(
    github: GitHubClient,
    *,
    ref: RepositoryRef,
    repository_full_name: str,
    pull: PullRequestInfo,
    suggestion: SuggestionRecord,
) -> CommitResult:
    if pull.state != "open":
        return CommitResult(ok=False, code="pull_request_closed", message="The pull request is closed")
    if pull.head_repo_full_name and pull.head_repo_full_name.lower() != repository_full_name.lower():
        return CommitResult(
            ok=False,
            code="fork_not_supported",
            message=(
                "The pull request comes from a fork, which the App can't push to; commit the fix on GitHub"
            ),
        )
    if pull.head_sha != suggestion.head_sha:
        return CommitResult(
            ok=False,
            code="head_moved",
            message="The pull request has newer commits than the reviewed one; re-run the review",
        )
    fetched = await github.get_file_content(ref, path=suggestion.file_path, git_ref=pull.head_sha)
    if fetched is None:
        return CommitResult(ok=False, code="file_changed", message="Those lines changed since the review")
    blob_sha, text = fetched
    updated = apply_suggestion_to_text(text, suggestion)
    if updated is None:
        return CommitResult(ok=False, code="file_changed", message="Those lines changed since the review")
    try:
        sha = await github.update_file(
            ref,
            path=suggestion.file_path,
            text=updated,
            blob_sha=blob_sha,
            branch=pull.head_ref,
            message=f"Apply Code Sentinel fix: {suggestion.title}",
        )
        return CommitResult(ok=True, commit_sha=sha)
    except Exception as exc:
        st = github_status(exc)
        if st in (403, 404):
            return CommitResult(
                ok=False,
                code="github_permission_missing",
                message="The GitHub App needs Contents: Read and write to commit fixes",
            )
        if st in (409, 422):
            return CommitResult(
                ok=False, code="head_moved", message="The branch changed while committing; re-run"
            )
        raise


def _overlaps(a: SuggestionRecord, b: SuggestionRecord) -> bool:
    return a.file_path == b.file_path and a.line_start <= b.line_end and b.line_start <= a.line_end


def _finding_fix_key(f: Finding) -> str:
    return f"{f.agent}|{f.rule_id}|{f.location.file_path}|{f.location.line_start}|{f.location.line_end}"


def _suggestion_fix_key(s: SuggestionRecord) -> str:
    return f"{s.agent.value}|{s.rule_id}|{s.file_path}|{s.line_start}|{s.line_end}"


def open_fixes(
    report: CombinedReport | None, threshold: float, head_sha: str, suggestions: list[SuggestionRecord]
) -> list[SuggestionRecord]:
    if report is None:
        return []
    posted_keys = {_finding_fix_key(f) for f in postable(report, threshold) if f.suggestion is not None}
    return [
        s
        for s in suggestions
        if s.state == SuggestionState.PROPOSED
        and s.head_sha == head_sha
        and _suggestion_fix_key(s) in posted_keys
    ]


async def apply_all_fixes(
    *,
    stores: Any,
    github: GitHubClient,
    review: ReviewRecord,
    repository: RepositoryRecord,
    user_id: UUID | None = None,
    requested_by: str,
    dashboard_url: str | None = None,
) -> CommitResult:
    if review.pr_number is None:
        return CommitResult(ok=False, code="pull_request_closed", message="No pull request for this review")
    owner, repo = (repository.full_name.split("/", 1) + [""])[:2]
    ref = PullRequestRef(
        owner=owner,
        repo=repo,
        installation_id=repository.github_installation_number,
        pull_number=review.pr_number,
    )
    pull = await github.get_pull_request(ref)
    if pull is None or pull.state != "open":
        return CommitResult(ok=False, code="pull_request_closed", message="The pull request is closed")
    if pull.head_repo_full_name and pull.head_repo_full_name.lower() != repository.full_name.lower():
        return CommitResult(
            ok=False,
            code="fork_not_supported",
            message="The pull request comes from a fork, which the App can't push to",
        )

    all_sug = await stores.suggestions_for_review(review.review_id)
    fixes = open_fixes(review.report, review.confidence_threshold, review.head_sha, all_sug)
    if not fixes:
        return CommitResult(ok=False, code="nothing_to_apply", message="No open fixes to apply")
    if any(f.head_sha != pull.head_sha for f in fixes):
        return CommitResult(
            ok=False,
            code="head_moved",
            message="The pull request has newer commits than the reviewed one; re-run the review",
        )

    chosen: list[SuggestionRecord] = []
    skipped_count = 0
    for fix in sorted(fixes, key=lambda f: FIX_PRIORITY.index(f.agent)):
        if any(_overlaps(other, fix) for other in chosen):
            skipped_count += 1
        else:
            chosen.append(fix)

    file_edits: list[tuple[str, str]] = []
    applied: list[SuggestionRecord] = []
    for path in dict.fromkeys(f.file_path for f in chosen):
        fetched = await github.get_file_content(ref, path=path, git_ref=pull.head_sha)
        text = fetched[1] if fetched else None
        changed = False
        for fix in sorted(
            (f for f in chosen if f.file_path == path), key=lambda f: f.line_start, reverse=True
        ):
            nxt = apply_suggestion_to_text(text, fix) if text is not None else None
            if nxt is None:
                skipped_count += 1
                continue
            text = nxt
            changed = True
            applied.append(fix)
        if changed and text is not None:
            file_edits.append((path, text))

    if not file_edits:
        return CommitResult(
            ok=False,
            code="nothing_to_apply",
            message="None of the fixes could still be applied; re-run the review",
        )

    sha = await github.commit_files(
        ref,
        branch=pull.head_ref,
        parent_sha=pull.head_sha,
        files=file_edits,
        message=f"Apply {len(applied)} Code Sentinel fix{'es' if len(applied) != 1 else ''}",
    )
    now = datetime.now(UTC)
    for fix in applied:
        await stores.accept_suggestion(fix.suggestion_id, user_id=user_id, commit_sha=sha, at=now)
    return CommitResult(ok=True, commit_sha=sha, applied=applied, skipped_count=skipped_count)


class ReviewPublisher:
    def __init__(
        self,
        *,
        github: GitHubClient,
        orchestrator: OrchestratorClientLike,
        logger: Logger,
        stores: Any | None = None,
        poll_interval_s: float = 2.0,
        timeout_s: float = 300.0,
    ) -> None:
        self._github = github
        self._orchestrator = orchestrator
        self._logger = logger
        self._stores = stores
        self._poll_interval_s = poll_interval_s
        self._timeout_s = timeout_s

    async def follow(
        self,
        *,
        ref: PullRequestRef,
        head_sha: str,
        job_id: UUID,
        review_id: UUID,
        request_id: str,
        threshold: float,
        blocking_agents: list[AgentKind],
        post_inline_comments: bool,
    ) -> None:
        log = self._logger.child({"requestId": request_id, "reviewId": str(review_id), "jobId": str(job_id)})
        try:
            check_run_id: int | None = None
            try:
                check_run_id = await self._github.create_check_run(ref, name=CHECK_NAME, head_sha=head_sha)
            except Exception as exc:
                log.warn("could not create the Check Run", {"error": exc})

            job = await self._wait_for_job(job_id, request_id, log)
            notes: list[str] = []
            if job is None:
                notes.append(f"The review did not finish within {round(self._timeout_s)} s.")
            elif post_inline_comments and ReviewJobStatus(job.status) != ReviewJobStatus.CANCELLED:
                comments = review_comments(job, threshold)
                if comments:
                    body = (
                        f"Code-Sentinel posted {len(comments)} comment{'s' if len(comments) != 1 else ''}; "
                        "the full report is on the **Code-Sentinel** check."
                    )
                    try:
                        gh_rev_id = await self._github.create_review(
                            ref, commit_id=head_sha, body=body, comments=comments
                        )
                        if self._stores is not None:
                            posted = await self._github.list_review_comments(ref, [gh_rev_id])
                            sugs = await self._stores.suggestions_for_review(review_id)
                            matched = match_posted_comments(sugs, posted)
                            await self._stores.record_posted(matched)
                    except Exception as exc:
                        log.warn("posting inline comments failed", {"error": exc})

            if check_run_id is None:
                return
            conclusion = check_run_conclusion(job, threshold, blocking_agents) if job else "neutral"
            output = (
                check_run_output(job, threshold, blocking_agents, notes)
                if job
                else CheckRunOutput(title="Review timed out", summary="\n\n".join(notes), annotations=[])
            )
            actions: list[CheckRunAction] = []
            if job and job.report and self._stores is not None:
                sugs = await self._stores.suggestions_for_review(review_id)
                if open_fixes(job.report, threshold, head_sha, sugs):
                    actions.append(
                        CheckRunAction(
                            label="Apply all fixes",
                            identifier=APPLY_ALL_ACTION,
                            description="Commit all open fixes in one commit",
                        )
                    )
            await self._github.complete_check_run(
                ref, check_run_id, conclusion=conclusion, output=output, actions=actions or None
            )
            if self._stores is not None:
                await self._stores.record_check_run(
                    review_id, check_run_id=check_run_id, conclusion=STORED_CONCLUSION[conclusion]
                )
        except Exception as exc:
            log.error("publishing the review to GitHub failed", {"error": exc})

    async def nothing_to_review(
        self, *, ref: PullRequestRef, head_sha: str, skipped_files: list[SkippedFile], request_id: str
    ) -> None:
        try:
            check_run_id = await self._github.create_check_run(ref, name=CHECK_NAME, head_sha=head_sha)
            await self._github.complete_check_run(
                ref, check_run_id, conclusion="neutral", output=nothing_to_review_output(skipped_files)
            )
        except Exception as exc:
            self._logger.warn(
                "could not post nothing-to-review Check Run", {"requestId": request_id, "error": exc}
            )

    async def _wait_for_job(self, job_id: UUID, request_id: str, log: Logger) -> ReviewJob | None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._timeout_s
        while True:
            try:
                job = await self._orchestrator.get_review_job(job_id, request_id=request_id)
                if is_terminal_job(job):
                    return job
            except OrchestratorCallError as exc:
                if exc.status == 404:
                    return None
                log.warn("polling the review job failed", {"error": exc})
            except Exception as exc:
                log.warn("polling the review job failed", {"error": exc})
            if loop.time() + self._poll_interval_s > deadline:
                return None
            await asyncio.sleep(self._poll_interval_s)
