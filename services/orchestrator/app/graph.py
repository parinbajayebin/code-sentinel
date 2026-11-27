from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TypedDict
from uuid import UUID, uuid4

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph

from cs_contracts import (
    ALL_AGENTS,
    AgentKind,
    AgentReviewOptions,
    AgentReviewRequest,
    AgentReviewResponse,
    AgentRunStatus,
    AgentRunSummary,
    ChangedFile,
    CombinedReport,
    Finding,
    OtherChange,
    ReviewJobRequest,
    SkippedFile,
)
from cs_llm import LlmProviderName

from .agents import AgentCallError, AgentClientLike, wake_agent
from .aggregation import AgentSkippedFiles, aggregate, build_coverage, merge_skipped_files
from .budget import LLM_AGENTS, LlmRouting, agent_budget_ms, plan_llm_review, reserve_batch, settle_call
from .config import DEFAULT_CONFIDENCE_THRESHOLD
from .context import SimilarIssueLookup

DEADLINE_MARGIN_MS = 2000

OnAgentRun = Callable[[AgentRunSummary], Any]


class ReviewState(TypedDict, total=False):
    review_id: UUID
    organization_id: UUID
    request_id: str | None
    files: list[ChangedFile]
    gateway_skipped_files: list[SkippedFile]
    enabled_agents: list[AgentKind]
    confidence_threshold: float
    agent_timeout_ms: int
    include_similar_past_issues: bool
    raw_findings: list[Finding]
    agent_runs: list[AgentRunSummary]
    agent_skipped_files: list[AgentSkippedFiles]
    report: CombinedReport | None


@dataclass
class _AgentOutcome:
    run: AgentRunSummary
    findings: list[Finding]
    skipped: list[SkippedFile]


def _strip_orchestrator_fields(finding: Finding) -> Finding:
    return finding.model_copy(
        update={
            "id": None,
            "similar_past_issues": None,
            "duplicate_count": None,
            "also_reported_by": None,
        }
    )


def _failed_run(agent: AgentKind, exc: BaseException) -> AgentRunSummary:
    if not isinstance(exc, AgentCallError):
        return AgentRunSummary(agent=agent, status=AgentRunStatus.FAILED, error_code="unexpected_error")
    if exc.kind == "timed_out":
        return AgentRunSummary(
            agent=agent,
            status=AgentRunStatus.TIMED_OUT,
            error_code="agent_timeout",
            latency_ms=exc.latency_ms,
        )
    if exc.kind == "http":
        return AgentRunSummary(
            agent=agent,
            status=AgentRunStatus.FAILED,
            error_code=f"http_{exc.status or 'error'}",
            latency_ms=exc.latency_ms,
        )
    if exc.kind == "invalid_response":
        return AgentRunSummary(
            agent=agent,
            status=AgentRunStatus.FAILED,
            error_code="invalid_response",
            latency_ms=exc.latency_ms,
        )
    return AgentRunSummary(
        agent=agent,
        status=AgentRunStatus.FAILED,
        error_code="network_error",
        latency_ms=exc.latency_ms,
    )


async def _send(
    client: AgentClientLike,
    state: ReviewState,
    files: list[ChangedFile],
    timeout_ms: int,
    llm_provider: LlmProviderName | None,
    other_changes: list[OtherChange] | None = None,
) -> AgentReviewResponse | BaseException:
    req = AgentReviewRequest(
        review_id=state["review_id"],
        files=files,
        other_changes=other_changes or None,
        confidence_threshold=state["confidence_threshold"],
        options=AgentReviewOptions(
            deadline_ms=max(0, timeout_ms - DEADLINE_MARGIN_MS),
            llm_provider=llm_provider,
        ),
    )
    try:
        return await client.review(req, request_id=state.get("request_id"), timeout_ms=timeout_ms)
    except Exception as exc:
        return exc


async def _run_once(agent: AgentKind, client: AgentClientLike, state: ReviewState) -> _AgentOutcome:
    started = time.perf_counter()
    res = await _send(client, state, state["files"], state["agent_timeout_ms"], None)
    if isinstance(res, BaseException):
        return _AgentOutcome(run=_failed_run(agent, res), findings=[], skipped=[])
    run = AgentRunSummary(
        agent=agent,
        status=AgentRunStatus.SUCCEEDED,
        findings_count=len(res.findings),
        latency_ms=round((time.perf_counter() - started) * 1000),
        llm_provider=res.llm.provider if res.llm else None,
    )
    return _AgentOutcome(
        run=run,
        findings=[_strip_orchestrator_fields(f) for f in res.findings],
        skipped=list(res.skipped_files or []),
    )


async def _run_llm_agent(
    agent: AgentKind, client: AgentClientLike, state: ReviewState, routing: LlmRouting
) -> _AgentOutcome:
    started = routing.now_ms()
    deadline_at = started + agent_budget_ms(agent, state["agent_timeout_ms"], routing.llm_agent_timeout_ms)
    plan = plan_llm_review(state["files"], routing.plan)
    skipped: list[SkippedFile] = list(plan.skipped)
    coros = []
    exhausted = False

    for batch in plan.batches:
        reserved = (
            None
            if exhausted
            else await reserve_batch(routing, batch.tokens + batch.other_tokens, deadline_at, agent)
        )
        if reserved is None:
            exhausted = True
            skipped.extend(SkippedFile(path=f.path, reason="over_budget") for f in batch.files)  # type: ignore[arg-type]
            continue
        timeout_ms = max(1, int(deadline_at - routing.now_ms()))

        async def _call(b=batch, res_call=reserved, t_ms=timeout_ms):
            result = await _send(client, state, b.files, t_ms, res_call.provider, b.other_changes)
            if not isinstance(result, BaseException):
                settle_call(routing, res_call, result.llm)
            return result

        coros.append(_call())

    results = list(await asyncio.gather(*coros)) if coros else []
    responses = [r for r in results if not isinstance(r, BaseException)]
    first_err = next((r for r in results if isinstance(r, BaseException)), None)
    findings = [_strip_orchestrator_fields(f) for r in responses for f in r.findings]
    for r in responses:
        skipped.extend(r.skipped_files or [])
    latency_ms = round(routing.now_ms() - started)

    if not coros:
        code = "llm_quota_exhausted" if exhausted else "no_reviewable_files"
        return _AgentOutcome(
            run=AgentRunSummary(agent=agent, status=AgentRunStatus.SKIPPED, error_code=code),
            findings=findings,
            skipped=skipped,
        )
    if not responses and first_err is not None:
        base_run = _failed_run(agent, first_err)
        return _AgentOutcome(
            run=base_run.model_copy(update={"latency_ms": latency_ms}),
            findings=findings,
            skipped=skipped,
        )

    if first_err is not None:
        run = _failed_run(agent, first_err).model_copy(
            update={"findings_count": len(findings), "latency_ms": latency_ms}
        )
    else:
        run = AgentRunSummary(
            agent=agent,
            status=AgentRunStatus.SUCCEEDED,
            findings_count=len(findings),
            latency_ms=latency_ms,
            error_code="llm_quota_exhausted" if exhausted else None,
        )
    providers = list(dict.fromkeys(r.llm.provider for r in responses if r.llm and r.llm.provider))
    if providers:
        run = run.model_copy(update={"llm_provider": ",".join(providers)})
    return _AgentOutcome(run=run, findings=findings, skipped=skipped)


def build_review_graph(
    *,
    clients: dict[AgentKind, AgentClientLike],
    routing: LlmRouting | None = None,
    similar_lookup: SimilarIssueLookup | None = None,
    agent_wake_ms: int = 0,
):
    """Builds the LangGraph review pipeline: START -> fan_out -> aggregate -> context -> threshold -> END."""

    async def fan_out(state: ReviewState, config: RunnableConfig | None = None) -> dict[str, Any]:
        on_agent_run: OnAgentRun | None = (config or {}).get("configurable", {}).get("on_agent_run")

        async def _run_one(agent: AgentKind) -> _AgentOutcome:
            client = clients.get(agent)
            if client is None:
                outcome = _AgentOutcome(
                    run=AgentRunSummary(
                        agent=agent, status=AgentRunStatus.SKIPPED, error_code="agent_not_configured"
                    ),
                    findings=[],
                    skipped=[],
                )
            else:
                if agent_wake_ms > 0:
                    await wake_agent(client, agent_wake_ms)
                if routing is not None and agent in LLM_AGENTS:
                    outcome = await _run_llm_agent(agent, client, state, routing)
                else:
                    outcome = await _run_once(agent, client, state)
            if on_agent_run is not None:
                try:
                    maybe = on_agent_run(outcome.run)
                    if asyncio.iscoroutine(maybe):
                        await maybe
                except Exception:
                    pass
            return outcome

        outcomes = list(await asyncio.gather(*(_run_one(a) for a in state["enabled_agents"])))
        agent_skipped = [
            AgentSkippedFiles(agent=agent, files=out.skipped)
            for agent, out in zip(state["enabled_agents"], outcomes, strict=True)
            if out.skipped
        ]
        return {
            "raw_findings": [f for out in outcomes for f in out.findings],
            "agent_runs": [out.run for out in outcomes],
            "agent_skipped_files": agent_skipped,
        }

    def aggregate_node(state: ReviewState) -> dict[str, Any]:
        runs = state["agent_runs"]
        agent_skips = state["agent_skipped_files"]
        gw_skips = state["gateway_skipped_files"]
        report = aggregate(
            review_id=state["review_id"],
            raw_findings=state["raw_findings"],
            agent_runs=runs,
            skipped_files=merge_skipped_files(gw_skips, agent_skips),
            coverage=build_coverage(state["files"], gw_skips, runs, agent_skips),
        )
        return {"report": report}

    async def context_node(state: ReviewState) -> dict[str, Any]:
        report = state.get("report")
        if report is None:
            return {}
        with_ids = [f if f.id is not None else f.model_copy(update={"id": uuid4()}) for f in report.findings]
        if similar_lookup is not None and state["include_similar_past_issues"]:
            findings = await similar_lookup.attach(
                with_ids,
                organization_id=state["organization_id"],
                review_id=state["review_id"],
                confidence_threshold=state["confidence_threshold"],
            )
        else:
            findings = with_ids
        return {"report": report.model_copy(update={"findings": findings})}

    def threshold_node(state: ReviewState) -> dict[str, Any]:
        report = state.get("report")
        if report is None:
            return {}
        return {"report": report.model_copy(update={"confidence_threshold": state["confidence_threshold"]})}

    builder = StateGraph(ReviewState)
    builder.add_node("fan_out", fan_out)
    builder.add_node("aggregate", aggregate_node)
    builder.add_node("context", context_node)
    builder.add_node("threshold", threshold_node)
    builder.add_edge(START, "fan_out")
    builder.add_edge("fan_out", "aggregate")
    builder.add_edge("aggregate", "context")
    builder.add_edge("context", "threshold")
    builder.add_edge("threshold", END)
    compiled = builder.compile()

    async def run(
        *,
        review_id: UUID,
        request: ReviewJobRequest,
        request_id: str | None = None,
        on_agent_run: OnAgentRun | None = None,
    ) -> CombinedReport:
        initial: ReviewState = {
            "review_id": review_id,
            "organization_id": request.organization_id,
            "request_id": request_id,
            "files": list(request.files),
            "gateway_skipped_files": list(request.skipped_files or []),
            "enabled_agents": list(request.enabled_agents)
            if request.enabled_agents is not None
            else list(ALL_AGENTS),
            "confidence_threshold": (
                request.confidence_threshold
                if request.confidence_threshold is not None
                else DEFAULT_CONFIDENCE_THRESHOLD
            ),
            "agent_timeout_ms": request.agent_timeout_ms,
            "include_similar_past_issues": request.include_similar_past_issues,
            "raw_findings": [],
            "agent_runs": [],
            "agent_skipped_files": [],
            "report": None,
        }
        cfg: RunnableConfig | None = (
            {"configurable": {"on_agent_run": on_agent_run}} if on_agent_run is not None else None
        )
        out_state = await compiled.ainvoke(initial, config=cfg)
        report = out_state.get("report")
        if report is None:
            raise RuntimeError(f"Review {review_id} finished without a report")
        return report

    return run
