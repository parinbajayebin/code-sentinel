from __future__ import annotations

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from cs_agent_kit import (
    AgentContext,
    AnalysisResult,
    analyze_per_file,
    create_agent_app,
    merge_rule_and_llm_findings,
    parse_patch,
)
from cs_contracts import (
    AgentKind,
    CapabilityRule,
    ChangedFile,
    CodeLocation,
    Finding,
    Language,
    Severity,
    Suggestion,
    SuggestionKind,
    issue_key,
)
from cs_service_kit import noop_logger


class FakeAgent:
    kind = AgentKind.SECURITY
    version = "1.0.0"
    languages = [Language.PYTHON]
    uses_llm = False
    produces_deterministic_fixes = False
    max_diff_bytes = 512
    max_file_tokens = 200
    rules: list[CapabilityRule] | None = [
        CapabilityRule(rule_id="security/demo", default_severity=Severity.WARNING)
    ]

    async def analyze(self, files: list[ChangedFile], context: AgentContext) -> AnalysisResult:
        findings, skipped = await analyze_per_file(
            files,
            context,
            lambda f: [
                Finding(
                    agent=self.kind,
                    rule_id="security/demo",
                    title="Demo",
                    description="Demo issue",
                    location=CodeLocation(file_path=f.path, line_start=1, line_end=1),
                    severity=Severity.WARNING,
                    confidence=0.9,
                )
            ],
        )
        return AnalysisResult(findings=findings, skipped=skipped)


def test_parse_patch_edge_cases() -> None:
    patch = (
        "diff --git a/a.py b/a.py\n"
        "--- a/a.py\n"
        "+++ b/a.py\n"
        "@@ -1,3 +1,3 @@\n"
        " a = 1\n"
        "-b = 2\n"
        "+b = 3\n"
        "\\ No newline at end of file\n"
    )
    parsed = parse_patch(patch)
    assert len(parsed.hunks) == 1
    assert [(line.line, line.text) for line in parsed.added_lines] == [(2, "b = 3")]


def test_agent_service_http_contract() -> None:
    app = create_agent_app(agent=FakeAgent(), service_token="tok-1", logger=noop_logger)
    client = TestClient(app)

    assert client.get("/healthz").json()["status"] == "ok"
    assert client.get("/v1/capabilities").json()["agent"] == "security"
    assert client.post("/v1/review", json={}).status_code == 401

    resp = client.post(
        "/v1/review",
        headers={"Authorization": "Bearer tok-1"},
        json={
            "reviewId": str(uuid4()),
            "files": [
                {"path": "app.py", "language": "python", "patch": "@@ -1 +1 @@\n+x=1"},
                {"path": "readme.md", "language": "unknown", "patch": "@@ -1 +1 @@\n+hi"},
            ],
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert len(data["findings"]) == 1
    assert data["analyzedFileCount"] == 1
    assert data["skippedFiles"] == [{"path": "readme.md", "reason": "unsupported_language"}]

    big = client.post(
        "/v1/review",
        headers={"Authorization": "Bearer tok-1"},
        content="{" + " " * 600 + "}",
    )
    assert big.status_code == 413


@pytest.mark.asyncio
async def test_merge_rule_and_llm_findings_moves_fix() -> None:
    rule = Finding(
        agent=AgentKind.SECURITY,
        rule_id="security/sqli",
        title="SQLi",
        description="rule",
        location=CodeLocation(file_path="a.py", line_start=10, line_end=10),
        severity=Severity.CRITICAL,
        confidence=0.95,
        cwe_id="CWE-89",
    )
    llm_dup = Finding(
        agent=AgentKind.SECURITY,
        rule_id="security/sql-injection",
        title="SQLi",
        description="llm",
        location=CodeLocation(file_path="a.py", line_start=9, line_end=11),
        severity=Severity.CRITICAL,
        confidence=0.9,
        cwe_id="CWE-89",
        suggestion=Suggestion(
            kind=SuggestionKind.AI_SUGGESTED,
            original_snippet="old",
            suggested_snippet="new",
        ),
    )
    merged = merge_rule_and_llm_findings([rule], [llm_dup], issue_key)
    assert len(merged) == 1
    assert merged[0].suggestion is not None
    assert merged[0].suggestion.suggested_snippet == "new"
