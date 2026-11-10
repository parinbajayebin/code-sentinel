from __future__ import annotations

import inspect
import time
from collections.abc import Awaitable, Callable

from cs_contracts import (
    AgentReviewOptions,
    AgentReviewRequest,
    AgentReviewResponse,
    ChangedFile,
    Finding,
    Language,
    SkippedFile,
    SkipReason,
)
from cs_llm import LlmClient, LlmUnavailableError, estimate_tokens
from cs_service_kit import Logger

from .agent import AgentContext, AgentLlmHandle, ReviewAgent


async def run_review(
    agent: ReviewAgent,
    request: AgentReviewRequest,
    *,
    request_id: str,
    logger: Logger,
    llm: LlmClient | None = None,
    now_ms: Callable[[], float] | None = None,
) -> AgentReviewResponse:
    clock = now_ms or (lambda: time.time() * 1000.0)
    started = clock()
    deadline_ms = request.options.deadline_ms if request.options else None
    deadline_at = None if deadline_ms is None else started + deadline_ms

    provider = request.options.llm_provider if request.options else None
    if provider is not None and (llm is None or not llm.has(provider)):
        raise LlmUnavailableError(provider)

    skipped: list[SkippedFile] = []
    eligible: list[ChangedFile] = []
    for file in request.files:
        lang = file.language if file.language != Language.UNKNOWN else (request.language or Language.UNKNOWN)
        if lang not in agent.languages:
            skipped.append(SkippedFile(path=file.path, reason=SkipReason.UNSUPPORTED_LANGUAGE))
        elif estimate_tokens(file.patch) > agent.max_file_tokens:
            skipped.append(SkippedFile(path=file.path, reason=SkipReason.TOO_LARGE))
        else:
            eligible.append(file.model_copy(update={"language": lang}))

    llm_handle = AgentLlmHandle(client=llm, provider=provider) if (provider and llm) else None
    context = AgentContext(
        review_id=request.review_id,
        request_id=request_id,
        logger=logger,
        deadline_at_ms=deadline_at,
        other_changes=list(request.other_changes or []),
        options=request.options or AgentReviewOptions(),
        llm=llm_handle,
    )

    if eligible:
        result = await agent.analyze(eligible, context)
    else:
        from .agent import AnalysisResult

        result = AnalysisResult(findings=[])

    agent_skipped = result.skipped or []
    skipped_paths = {s.path for s in agent_skipped}
    findings = [f.model_copy(update={"agent": agent.kind}) for f in result.findings]

    return AgentReviewResponse(
        review_id=request.review_id,
        agent=agent.kind,
        service_version=agent.version,
        findings=findings,
        analyzed_file_count=len([f for f in eligible if f.path not in skipped_paths]),
        skipped_files=[*skipped, *agent_skipped],
        llm=result.llm,
        latency_ms=max(0, round(clock() - started)),
    )


async def analyze_per_file(
    files: list[ChangedFile],
    context: AgentContext,
    analyze_file: Callable[[ChangedFile], list[Finding] | Awaitable[list[Finding]]],
    *,
    now_ms: Callable[[], float] | None = None,
) -> tuple[list[Finding], list[SkippedFile]]:
    clock = now_ms or (lambda: time.time() * 1000.0)
    results: list[Finding] = []
    skipped: list[SkippedFile] = []
    for file in files:
        if context.is_expired(clock()):
            skipped.append(SkippedFile(path=file.path, reason=SkipReason.OVER_BUDGET))
            continue
        out = analyze_file(file)
        if inspect.isawaitable(out):
            results.extend(await out)
        else:
            results.extend(out)
    return results, skipped
