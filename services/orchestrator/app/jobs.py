from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Protocol, cast
from uuid import UUID, uuid4

from sqlalchemy import select, text, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cs_contracts import (
    AgentKind,
    AgentRunSummary,
    ApiError,
    CombinedReport,
    ReviewJob,
    ReviewJobRequest,
    ReviewJobStatus,
    ReviewTrigger,
)
from cs_db import AgentRunRow, FindingRow, ReviewRow, SuggestionRow
from cs_service_kit import Logger, unprocessable

from .aggregation import count_changed_lines, dedupe_key, severity_rank
from .budget import agent_budget_ms
from .config import DEFAULT_AGENT_TIMEOUT_MS, DEFAULT_CONFIDENCE_THRESHOLD

TERMINAL_JOB_STATUSES = {
    ReviewJobStatus.COMPLETED,
    ReviewJobStatus.PARTIAL,
    ReviewJobStatus.FAILED,
    ReviewJobStatus.CANCELLED,
}
ACTIVE_DB_STATUSES = ("queued", "running")
ORPHANED_ERROR = ApiError(
    code="orchestrator_restarted", message="The review was interrupted before it finished"
)


def is_terminal(status: ReviewJobStatus | str) -> bool:
    return ReviewJobStatus(status) in TERMINAL_JOB_STATUSES


def pull_request_commit_key(request: ReviewJobRequest) -> str | None:
    if (
        request.trigger != ReviewTrigger.GITHUB_PULL_REQUEST
        or not request.pull_request
        or not request.pull_request.number
    ):
        return None
    return f"{request.repository_id}:{request.pull_request.number}:{request.head_sha}"


class JobStore(Protocol):
    async def get(self, job_id: UUID) -> ReviewJob | None: ...
    async def find_by_idempotency_key(self, key: str) -> ReviewJob | None: ...
    async def insert(
        self, job: ReviewJob, request: ReviewJobRequest, idempotency_key: str | None = None
    ) -> tuple[ReviewJob, bool]: ...
    async def mark_running(self, job_id: UUID, started_at: datetime) -> None: ...
    async def record_agent_run(self, job_id: UUID, run: AgentRunSummary) -> None: ...
    async def complete(self, job: ReviewJob, request: ReviewJobRequest | None = None) -> bool: ...


class InMemoryJobStore:
    def __init__(self) -> None:
        self._jobs: dict[UUID, ReviewJob] = {}
        self._by_key: dict[str, UUID] = {}
        self._by_pr_head: dict[str, UUID] = {}

    async def get(self, job_id: UUID) -> ReviewJob | None:
        return self._jobs.get(job_id)

    async def find_by_idempotency_key(self, key: str) -> ReviewJob | None:
        jid = self._by_key.get(key)
        return self._jobs.get(jid) if jid else None

    async def insert(
        self, job: ReviewJob, request: ReviewJobRequest, idempotency_key: str | None = None
    ) -> tuple[ReviewJob, bool]:
        if idempotency_key and idempotency_key in self._by_key:
            return self._jobs[self._by_key[idempotency_key]], False
        pr_key = pull_request_commit_key(request)
        if pr_key and pr_key in self._by_pr_head:
            return self._jobs[self._by_pr_head[pr_key]], False
        self._jobs[job.job_id] = job
        if idempotency_key:
            self._by_key[idempotency_key] = job.job_id
        if pr_key:
            self._by_pr_head[pr_key] = job.job_id
        return job, True

    async def mark_running(self, job_id: UUID, started_at: datetime) -> None:
        job = self._jobs.get(job_id)
        if job is None:
            raise KeyError(f"Unknown review job {job_id}")
        if not is_terminal(job.status):
            self._jobs[job_id] = job.model_copy(
                update={"status": ReviewJobStatus.RUNNING, "started_at": started_at}
            )

    async def record_agent_run(self, job_id: UUID, run: AgentRunSummary) -> None:
        job = self._jobs.get(job_id)
        if job is None or job.status != ReviewJobStatus.RUNNING:
            return
        runs = list(job.agent_runs or [])
        runs.append(run)
        self._jobs[job_id] = job.model_copy(update={"agent_runs": runs})

    async def complete(self, job: ReviewJob, request: ReviewJobRequest | None = None) -> bool:
        existing = self._jobs.get(job.job_id)
        if existing is None or is_terminal(existing.status):
            return False
        self._jobs[job.job_id] = job
        return True


class SqlJobStore:
    """Persists review jobs in `reviews` + `agent_runs`, `findings`, `suggestions`."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        llm_agent_timeout_ms: int | None = None,
    ) -> None:
        self._sessions = session_factory
        self._llm_agent_timeout_ms = llm_agent_timeout_ms

    async def get(self, job_id: UUID) -> ReviewJob | None:
        async with self._sessions() as session:
            row = (
                await session.execute(select(ReviewRow).where(ReviewRow.job_id == job_id))
            ).scalar_one_or_none()
            return _row_to_job(row) if row else None

    async def find_by_idempotency_key(self, key: str) -> ReviewJob | None:
        async with self._sessions() as session:
            row = (
                await session.execute(select(ReviewRow).where(ReviewRow.idempotency_key == key))
            ).scalar_one_or_none()
            return _row_to_job(row) if row else None

    async def insert(
        self, job: ReviewJob, request: ReviewJobRequest, idempotency_key: str | None = None
    ) -> tuple[ReviewJob, bool]:
        threshold = (
            request.confidence_threshold
            if request.confidence_threshold is not None
            else DEFAULT_CONFIDENCE_THRESHOLD
        )
        row = ReviewRow(
            id=job.review_id,
            job_id=job.job_id,
            idempotency_key=idempotency_key,
            organization_id=request.organization_id,
            repository_id=request.repository_id,
            trigger=str(request.trigger.value if hasattr(request.trigger, "value") else request.trigger),
            triggered_by_user_id=request.triggered_by_user_id,
            pr_number=request.pull_request.number if request.pull_request else None,
            pr_title=request.pull_request.title if request.pull_request else None,
            head_ref=request.pull_request.head_ref if request.pull_request else None,
            base_ref=request.pull_request.base_ref if request.pull_request else None,
            head_sha=request.head_sha,
            base_sha=request.base_sha,
            changed_files_count=len(request.files) + len(request.skipped_files or []),
            changed_lines_count=sum(count_changed_lines(f.patch) for f in request.files),
            status="queued",
            confidence_threshold=Decimal(str(threshold)),
            created_at=job.created_at,
        )
        async with self._sessions() as session:
            try:
                session.add(row)
                await session.commit()
                return job, True
            except IntegrityError:
                await session.rollback()
                existing = await self._find_existing(session, request, idempotency_key)
                if existing is None:
                    raise
                return existing, False

    async def _find_existing(
        self, session: AsyncSession, request: ReviewJobRequest, idempotency_key: str | None
    ) -> ReviewJob | None:
        if idempotency_key is not None:
            row = (
                await session.execute(select(ReviewRow).where(ReviewRow.idempotency_key == idempotency_key))
            ).scalar_one_or_none()
            if row:
                return _row_to_job(row)
        if pull_request_commit_key(request) is None:
            return None
        row = (
            await session.execute(
                select(ReviewRow).where(
                    ReviewRow.repository_id == request.repository_id,
                    ReviewRow.pr_number == (request.pull_request.number if request.pull_request else None),
                    ReviewRow.head_sha == request.head_sha,
                    ReviewRow.trigger == "github_pull_request",
                )
            )
        ).scalar_one_or_none()
        return _row_to_job(row) if row else None

    async def mark_running(self, job_id: UUID, started_at: datetime) -> None:
        async with self._sessions() as session:
            res = await session.execute(
                update(ReviewRow)
                .where(ReviewRow.job_id == job_id, ReviewRow.status.in_(ACTIVE_DB_STATUSES))
                .values(status="running", started_at=started_at)
            )
            await session.commit()
            if (cast(CursorResult[Any], res).rowcount or 0) == 0:
                exists = (
                    await session.execute(select(ReviewRow.id).where(ReviewRow.job_id == job_id))
                ).scalar_one_or_none()
                if exists is None:
                    raise KeyError(f"Unknown review job {job_id}")

    async def record_agent_run(self, job_id: UUID, run: AgentRunSummary) -> None:
        async with self._sessions() as session:
            await session.execute(
                text(
                    """
                    UPDATE reviews
                       SET agent_progress = coalesce(agent_progress, '[]'::jsonb)
                           || jsonb_build_array(CAST(:run AS jsonb))
                     WHERE job_id = :job_id AND status = 'running'
                    """
                ),
                {"job_id": job_id, "run": json.dumps(run.to_wire())},
            )
            await session.commit()

    async def complete(self, job: ReviewJob, request: ReviewJobRequest | None = None) -> bool:
        duration_ms = None
        if job.report and job.report.duration_ms is not None:
            duration_ms = job.report.duration_ms
        elif job.started_at and job.completed_at:
            duration_ms = max(0, round((job.completed_at - job.started_at).total_seconds() * 1000))

        values: dict[str, Any] = {
            "status": str(job.status.value if hasattr(job.status, "value") else job.status),
            "duration_ms": duration_ms,
        }
        if job.started_at:
            values["started_at"] = job.started_at
        if job.completed_at:
            values["completed_at"] = job.completed_at
        if job.report:
            values["report"] = job.report.to_wire()
        if job.error:
            values["error"] = job.error.to_wire()
            values["error_message"] = job.error.message

        async with self._sessions() as session:
            async with session.begin():
                res = await session.execute(
                    update(ReviewRow)
                    .where(ReviewRow.job_id == job.job_id, ReviewRow.status.in_(ACTIVE_DB_STATUSES))
                    .values(**values)
                )
                if (cast(CursorResult[Any], res).rowcount or 0) == 0:
                    return False
                if job.report is not None:
                    await self._write_report_rows(
                        session, job.review_id, job.report, request, job.completed_at
                    )
                    await _supersede_older_suggestions(session, job.review_id)
            return True

    async def _write_report_rows(
        self,
        session: AsyncSession,
        review_id: UUID,
        report: CombinedReport,
        request: ReviewJobRequest | None,
        completed_at: datetime | None,
    ) -> None:
        run_ids: dict[AgentKind, UUID] = {}
        timeout_base = request.agent_timeout_ms if request else DEFAULT_AGENT_TIMEOUT_MS
        for run in report.agent_runs:
            agent = AgentKind(run.agent)
            run_id = uuid4()
            run_ids[agent] = run_id
            session.add(
                AgentRunRow(
                    id=run_id,
                    review_id=review_id,
                    agent=agent.value,
                    status=str(run.status.value if hasattr(run.status, "value") else run.status),
                    llm_provider=run.llm_provider,
                    findings_count=run.findings_count or 0,
                    latency_ms=run.latency_ms,
                    timeout_ms=agent_budget_ms(agent, timeout_base, self._llm_agent_timeout_ms),
                    error_code=run.error_code,
                    finished_at=completed_at,
                )
            )
        await session.flush()

        for finding in report.findings:
            agent = AgentKind(finding.agent)
            agent_run_id = run_ids[agent]
            fid = finding.id or uuid4()
            session.add(
                FindingRow(
                    id=fid,
                    review_id=review_id,
                    agent_run_id=agent_run_id,
                    agent=agent.value,
                    rule_id=finding.rule_id,
                    title=finding.title,
                    description=finding.description,
                    file_path=finding.location.file_path,
                    line_start=finding.location.line_start,
                    line_end=finding.location.line_end,
                    severity=str(
                        finding.severity.value if hasattr(finding.severity, "value") else finding.severity
                    ),
                    confidence=Decimal(str(finding.confidence)),
                    severity_rank=severity_rank(finding.severity),
                    cwe_id=finding.cwe_id,
                    dedupe_key=dedupe_key(finding),
                    duplicate_count=finding.duplicate_count or 1,
                )
            )
            await session.flush()
            if finding.suggestion is not None:
                session.add(
                    SuggestionRow(
                        finding_id=fid,
                        kind=str(
                            finding.suggestion.kind.value
                            if hasattr(finding.suggestion.kind, "value")
                            else finding.suggestion.kind
                        ),
                        state="proposed",
                        original_snippet=finding.suggestion.original_snippet,
                        suggested_snippet=finding.suggestion.suggested_snippet,
                        explanation=finding.suggestion.explanation,
                    )
                )

    async def fail_orphaned(self, completed_at: datetime) -> int:
        async with self._sessions() as session:
            res = await session.execute(
                update(ReviewRow)
                .where(ReviewRow.status.in_(ACTIVE_DB_STATUSES))
                .values(
                    status="failed",
                    completed_at=completed_at,
                    error=ORPHANED_ERROR.to_wire(),
                    error_message=ORPHANED_ERROR.message,
                )
            )
            await session.commit()
            return int(cast(CursorResult[Any], res).rowcount or 0)


async def _supersede_older_suggestions(session: AsyncSession, review_id: UUID) -> None:
    review = (
        await session.execute(
            select(ReviewRow.repository_id, ReviewRow.pr_number, ReviewRow.created_at).where(
                ReviewRow.id == review_id
            )
        )
    ).first()
    if review is None or review.pr_number is None:
        return
    await session.execute(
        text(
            """
            UPDATE suggestions s
               SET state = 'superseded'
              FROM findings f
              JOIN reviews r ON r.id = f.review_id
             WHERE s.finding_id = f.id
               AND s.state = 'proposed'
               AND r.repository_id = :repo_id
               AND r.pr_number = :pr_num
               AND r.created_at < :created_at
               AND r.id <> :review_id
            """
        ),
        {
            "repo_id": review.repository_id,
            "pr_num": review.pr_number,
            "created_at": review.created_at,
            "review_id": review_id,
        },
    )


def _row_to_job(row: ReviewRow) -> ReviewJob:
    report = CombinedReport.model_validate(row.report) if row.report else None
    progress = (
        [AgentRunSummary.model_validate(item) for item in row.agent_progress]
        if (not report and isinstance(row.agent_progress, list) and row.agent_progress)
        else None
    )
    return ReviewJob(
        job_id=row.job_id or row.id,
        review_id=row.id,
        status=ReviewJobStatus(row.status),
        created_at=row.created_at,
        started_at=row.started_at,
        completed_at=row.completed_at,
        agent_runs=report.agent_runs if report else progress,
        report=report,
        error=ApiError.model_validate(row.error) if row.error else None,
    )


class ReviewJobController:
    def __init__(
        self,
        *,
        run: Callable[..., Awaitable[CombinedReport]],
        store: JobStore,
        logger: Logger,
        after_complete: Callable[[ReviewJob, ReviewJobRequest], Awaitable[None]] | None = None,
    ) -> None:
        self._run = run
        self._store = store
        self._logger = logger
        self._after_complete = after_complete
        self._tasks: dict[UUID, asyncio.Task[None]] = {}

    async def create_job(
        self,
        request: ReviewJobRequest,
        *,
        idempotency_key: str | None = None,
        request_id: str | None = None,
    ) -> tuple[ReviewJob, bool]:
        if idempotency_key is not None:
            existing = await self._store.find_by_idempotency_key(idempotency_key)
            if existing is not None:
                return existing, False
        if request.enabled_agents is not None and len(request.enabled_agents) == 0:
            raise unprocessable("no_agents_enabled", "No agents are enabled for this repository")
        if request.callback_url is not None:
            self._logger.warn(
                "callbackUrl is not supported yet; poll the job instead", {"requestId": request_id}
            )

        job = ReviewJob(
            job_id=uuid4(),
            review_id=uuid4(),
            status=ReviewJobStatus.QUEUED,
            created_at=datetime.now(UTC),
        )
        stored, created = await self._store.insert(job, request, idempotency_key)
        if not created:
            return stored, False

        task = asyncio.create_task(self._execute(job, request, request_id))
        self._tasks[job.job_id] = task
        return job, True

    async def get_job(self, job_id: UUID) -> ReviewJob | None:
        return await self._store.get(job_id)

    async def cancel_job(self, job_id: UUID) -> ReviewJob | None:
        job = await self._store.get(job_id)
        if job is None or is_terminal(job.status):
            return job
        cancelled = job.model_copy(
            update={"status": ReviewJobStatus.CANCELLED, "completed_at": datetime.now(UTC)}
        )
        if not await self._store.complete(cancelled):
            return await self._store.get(job_id)
        task = self._tasks.get(job_id)
        if task is not None and not task.done():
            task.cancel()
        return cancelled

    async def _execute(self, job: ReviewJob, request: ReviewJobRequest, request_id: str | None) -> None:
        started_at = datetime.now(UTC)
        log_fields = {"jobId": str(job.job_id), "reviewId": str(job.review_id), "requestId": request_id}

        def _on_run(run: AgentRunSummary) -> None:
            asyncio.create_task(self._record_progress(job.job_id, run, log_fields))

        try:
            await self._store.mark_running(job.job_id, started_at)
            report = await self._run(
                review_id=job.review_id,
                request=request,
                request_id=request_id,
                on_agent_run=_on_run,
            )
            finished = job.model_copy(
                update={
                    "started_at": started_at,
                    "status": ReviewJobStatus(report.status),
                    "agent_runs": report.agent_runs,
                    "report": report,
                }
            )
            await self._finish(finished, request)
            self._logger.info("review job finished", {**log_fields, "status": str(report.status)})
        except asyncio.CancelledError:
            return
        except Exception as exc:
            self._logger.error("review job failed", {**log_fields, "error": exc})
            failed = job.model_copy(
                update={
                    "started_at": started_at,
                    "status": ReviewJobStatus.FAILED,
                    "error": ApiError(code="internal_error", message="The review could not be completed"),
                }
            )
            await self._finish(failed, request)
        finally:
            self._tasks.pop(job.job_id, None)

    async def _record_progress(self, job_id: UUID, run: AgentRunSummary, log_fields: dict[str, Any]) -> None:
        try:
            await self._store.record_agent_run(job_id, run)
        except Exception as exc:
            self._logger.warn(
                "agent progress not recorded", {**log_fields, "agent": str(run.agent), "error": exc}
            )

    async def _finish(self, job: ReviewJob, request: ReviewJobRequest) -> None:
        finished = job.model_copy(update={"completed_at": datetime.now(UTC)})
        if not await self._store.complete(finished, request) or self._after_complete is None:
            return
        try:
            await self._after_complete(finished, request)
        except Exception as exc:
            self._logger.error(
                "after-review step failed",
                {"jobId": str(job.job_id), "reviewId": str(job.review_id), "error": exc},
            )
