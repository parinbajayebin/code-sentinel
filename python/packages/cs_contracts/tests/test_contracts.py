from __future__ import annotations

from uuid import uuid4

import pytest

from cs_contracts import (
    AgentKind,
    AgentReviewRequest,
    ChangedFile,
    Language,
    RepositoryConfigUpdate,
    ReviewJobRequest,
    ReviewTrigger,
    is_step_up_fresh,
    issue_key,
)


def test_camel_case_roundtrip() -> None:
    rid = uuid4()
    req = AgentReviewRequest(
        review_id=rid,
        files=[
            ChangedFile(
                path="src/app.py",
                language=Language.PYTHON,
                patch="@@ -1 +1 @@\n+print(1)",
            )
        ],
    )
    wire = req.to_wire()
    assert wire["reviewId"] == str(rid)
    assert wire["files"][0]["changeType"] == "modified"
    parsed = AgentReviewRequest.model_validate(wire)
    assert parsed.review_id == rid


def test_issue_key_groups_cwe_families() -> None:
    assert issue_key({"cweId": "CWE-321", "ruleId": "llm/key"}) == "hardcoded-credentials"
    assert issue_key({"cweId": "CWE-798", "ruleId": "security/aws"}) == "hardcoded-credentials"
    assert issue_key({"cweId": "CWE-89", "ruleId": "security/sqli"}) == "sql-injection"
    assert issue_key({"ruleId": "style/eqeqeq"}) == "style/eqeqeq"


def test_repository_config_update_validation() -> None:
    with pytest.raises(ValueError, match="Each agent may appear once"):
        RepositoryConfigUpdate.model_validate(
            {
                "agents": [
                    {"agent": "security", "mode": "comment"},
                    {"agent": "security", "mode": "block"},
                ]
            }
        )
    with pytest.raises(ValueError, match="Branch patterns cannot contain '\\.\\.'"):
        RepositoryConfigUpdate.model_validate({"reviewBranches": ["release/.."]})


def test_review_job_defaults() -> None:
    job = ReviewJobRequest.model_validate(
        {
            "repositoryId": str(uuid4()),
            "organizationId": str(uuid4()),
            "trigger": ReviewTrigger.GITHUB_PULL_REQUEST,
            "headSha": "a" * 40,
            "files": [{"path": "a.py", "language": "python", "patch": "@@ -1 +1 @@\n+x=1"}],
        }
    )
    assert job.agent_timeout_ms == 20000
    assert job.include_similar_past_issues is True


def test_step_up_freshness() -> None:
    now_ms = 1_700_000_000_000.0
    now_s = now_ms / 1000.0
    assert is_step_up_fresh({"aal": "aal2", "amr": [{"method": "totp", "timestamp": now_s - 60}]}, now_ms)
    assert not is_step_up_fresh({"aal": "aal1", "amr": [{"method": "totp", "timestamp": now_s}]}, now_ms)
    expired_totp = {"aal": "aal2", "amr": [{"method": "totp", "timestamp": now_s - 700}]}
    assert not is_step_up_fresh(expired_totp, now_ms)
    assert AgentKind.SECURITY.value == "security"
