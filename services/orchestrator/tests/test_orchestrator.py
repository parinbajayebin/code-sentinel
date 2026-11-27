from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from cs_contracts import (
    AgentKind,
    AgentReviewRequest,
    AgentReviewResponse,
    ChangedFile,
    CodeLocation,
    Finding,
    Health,
    HealthStatus,
    Language,
    ReviewJobRequest,
    ReviewTrigger,
    Severity,
    Suggestion,
    SuggestionKind,
)
from cs_service_kit import noop_logger


def _load_orch():
    pkg_dir = Path(__file__).resolve().parents[1] / "app"
    pkg_spec = importlib.util.spec_from_file_location(
        "orch_app", pkg_dir / "__init__.py", submodule_search_locations=[str(pkg_dir)]
    )
    assert pkg_spec and pkg_spec.loader
    sys.modules["orch_app"] = importlib.util.module_from_spec(pkg_spec)
    mods = {}
    for name in ("config", "agents", "budget", "aggregation", "context", "graph", "jobs", "metrics", "app"):
        spec = importlib.util.spec_from_file_location(f"orch_app.{name}", pkg_dir / f"{name}.py")
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules[f"orch_app.{name}"] = mod
        spec.loader.exec_module(mod)
        mods[name] = mod
    return mods


def test_related_files_and_plan_llm_review() -> None:
    mods = _load_orch()
    budget = mods["budget"]

    files = [
        ChangedFile(
            path="src/routes/orders.ts",
            language=Language.TYPESCRIPT,
            patch='@@ -1 +1 @@\n+import { tax } from "../lib/tax";\n',
        ),
        ChangedFile(
            path="src/lib/tax.ts",
            language=Language.TYPESCRIPT,
            patch="@@ -1 +1 @@\n+export const tax = 0.1;\n",
        ),
        ChangedFile(
            path="README.md",
            language=Language.UNKNOWN,
            patch="@@ -1 +1 @@\n+# Docs\n",
        ),
    ]
    groups = budget.related_file_groups(files)
    assert [0, 1] in groups

    plan = budget.plan_llm_review(
        files,
        budget.PlanLimits(
            max_file_tokens=5000, max_batch_tokens=10000, review_max_tokens=20000, other_changes_tokens=2000
        ),
    )
    assert len(plan.batches) == 1
    assert [f.path for f in plan.batches[0].files] == ["src/routes/orders.ts", "src/lib/tax.ts", "README.md"]


def test_aggregator_dedupes_clubs_and_ranks() -> None:
    mods = _load_orch()
    agg_mod = mods["aggregation"]
    f1 = Finding(
        agent=AgentKind.SECURITY,
        rule_id="security/sql-injection",
        title="SQLi",
        description="rule",
        location=CodeLocation(file_path="a.py", line_start=10, line_end=10),
        severity=Severity.CRITICAL,
        confidence=0.9,
        cwe_id="CWE-89",
    )
    f2 = Finding(
        agent=AgentKind.LOGIC,
        rule_id="logic/sqli",
        title="SQLi",
        description="logic",
        location=CodeLocation(file_path="a.py", line_start=10, line_end=10),
        severity=Severity.WARNING,
        confidence=0.85,
        cwe_id="CWE-89",
        suggestion=Suggestion(
            kind=SuggestionKind.AI_SUGGESTED,
            original_snippet="old",
            suggested_snippet="new",
        ),
    )
    f3 = Finding(
        agent=AgentKind.STYLE,
        rule_id="style/prettier",
        title="Format",
        description="fmt",
        location=CodeLocation(file_path="a.py", line_start=20, line_end=20),
        severity=Severity.INFO,
        confidence=1.0,
        suggestion=Suggestion(
            kind=SuggestionKind.DETERMINISTIC,
            original_snippet="x=1",
            suggested_snippet="x = 1",
        ),
    )
    report = agg_mod.aggregate(
        review_id=uuid4(),
        raw_findings=[f1, f2, f3],
        agent_runs=[],
    )
    assert len(report.findings) == 2
    assert report.findings[0].severity == Severity.CRITICAL
    assert report.findings[0].duplicate_count == 2
    assert report.findings[0].also_reported_by is not None
    assert report.summary.critical_count == 1
    assert report.summary.auto_fixed_count == 1
    assert report.summary.suggested_fix_count == 1


@pytest.mark.asyncio
async def test_langgraph_review_pipeline() -> None:
    mods = _load_orch()
    graph_mod = mods["graph"]
    agents_mod = mods["agents"]

    class OkClient:
        def __init__(self, agent: AgentKind) -> None:
            self.agent = agent

        async def review(self, request: AgentReviewRequest, **_kwargs) -> AgentReviewResponse:
            return AgentReviewResponse(
                review_id=request.review_id,
                agent=self.agent,
                findings=[
                    Finding(
                        agent=self.agent,
                        rule_id=f"{self.agent.value}/test",
                        title="Issue",
                        description="Desc",
                        location=CodeLocation(file_path="a.py", line_start=1, line_end=1),
                        severity=Severity.WARNING,
                        confidence=0.9,
                    )
                ],
                analyzed_file_count=1,
            )

        async def health(self, **_kwargs) -> Health:
            return Health(status=HealthStatus.OK, version="1.0.0")

    class TimeoutClient:
        agent = AgentKind.LOGIC

        async def review(self, request: AgentReviewRequest, **_kwargs) -> AgentReviewResponse:
            raise agents_mod.AgentCallError(
                "timed out", agent=AgentKind.LOGIC, kind="timed_out", latency_ms=100
            )

        async def health(self, **_kwargs) -> Health:
            return Health(status=HealthStatus.OK)

    run_graph = graph_mod.build_review_graph(
        clients={AgentKind.SECURITY: OkClient(AgentKind.SECURITY), AgentKind.LOGIC: TimeoutClient()}
    )
    req = ReviewJobRequest(
        repository_id=uuid4(),
        organization_id=uuid4(),
        trigger=ReviewTrigger.DASHBOARD_MANUAL,
        head_sha="a" * 40,
        files=[ChangedFile(path="a.py", language=Language.PYTHON, patch="@@ -1 +1 @@\n+x=1")],
        enabled_agents=[AgentKind.SECURITY, AgentKind.LOGIC, AgentKind.STYLE],
    )
    report = await run_graph(review_id=uuid4(), request=req)
    assert report.status == "partial"
    assert len(report.findings) == 1
    assert report.findings[0].id is not None
    statuses = {str(r.agent): str(r.status) for r in report.agent_runs}
    assert statuses == {"security": "succeeded", "logic": "timed_out", "style": "skipped"}


def test_orchestrator_http_endpoints() -> None:
    mods = _load_orch()
    app_mod = mods["app"]
    jobs_mod = mods["jobs"]
    graph_mod = mods["graph"]

    class HealthyClient:
        def __init__(self, agent: AgentKind) -> None:
            self.agent = agent

        async def review(self, request: AgentReviewRequest, **_kwargs) -> AgentReviewResponse:
            return AgentReviewResponse(
                review_id=request.review_id, agent=self.agent, findings=[], analyzed_file_count=1
            )

        async def health(self, **_kwargs) -> Health:
            return Health(status=HealthStatus.OK, version="1.0.0")

    clients = {AgentKind.SECURITY: HealthyClient(AgentKind.SECURITY)}
    run_graph = graph_mod.build_review_graph(clients=clients)
    store = jobs_mod.InMemoryJobStore()
    controller = jobs_mod.ReviewJobController(run=run_graph, store=store, logger=noop_logger)
    fastapi_app = app_mod.create_orchestrator_app(
        service_token="orch-secret",
        logger=noop_logger,
        controller=controller,
        clients=clients,
    )

    with TestClient(fastapi_app) as client:
        assert client.get("/healthz").json()["status"] == "ok"
        assert client.post("/internal/v1/review-jobs", json={}).status_code == 401

        payload = {
            "repositoryId": str(uuid4()),
            "organizationId": str(uuid4()),
            "trigger": "dashboard_manual",
            "headSha": "b" * 40,
            "files": [{"path": "a.py", "language": "python", "patch": "@@ -1 +1 @@\n+x=1"}],
            "enabledAgents": ["security"],
        }
        r1 = client.post(
            "/internal/v1/review-jobs",
            headers={"Authorization": "Bearer orch-secret", "Idempotency-Key": "deliv-1"},
            json=payload,
        )
        assert r1.status_code == 202
        job_id = r1.json()["jobId"]

        r2 = client.post(
            "/internal/v1/review-jobs",
            headers={"Authorization": "Bearer orch-secret", "Idempotency-Key": "deliv-1"},
            json=payload,
        )
        assert r2.status_code == 200
        assert r2.json()["jobId"] == job_id

        # Let background task finish
        asyncio.run(asyncio.sleep(0.05))
        r_get = client.get(
            f"/internal/v1/review-jobs/{job_id}", headers={"Authorization": "Bearer orch-secret"}
        )
        assert r_get.status_code == 200
        assert r_get.json()["status"] == "completed"

        r_health = client.get("/internal/v1/agents/health", headers={"Authorization": "Bearer orch-secret"})
        assert r_health.status_code == 200
        assert len(r_health.json()["agents"]) == 5
