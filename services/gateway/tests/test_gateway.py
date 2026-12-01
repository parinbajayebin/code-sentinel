from __future__ import annotations

import hashlib
import hmac
import importlib.util
import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient

from cs_contracts import (
    AgentKind,
    AgentRunStatus,
    AgentRunSummary,
    CodeLocation,
    CombinedReport,
    Finding,
    Health,
    HealthStatus,
    OrgRole,
    ReviewJob,
    ReviewJobRequest,
    ReviewJobStatus,
    ReviewStatus,
    ReviewSummary,
    ReviewTrigger,
    Severity,
    Suggestion,
    SuggestionKind,
    SuggestionState,
)
from cs_service_kit import noop_logger


def _load_gw():
    pkg_dir = Path(__file__).resolve().parents[1] / "app"
    pkg_spec = importlib.util.spec_from_file_location(
        "gw_app", pkg_dir / "__init__.py", submodule_search_locations=[str(pkg_dir)]
    )
    assert pkg_spec and pkg_spec.loader
    sys.modules["gw_app"] = importlib.util.module_from_spec(pkg_spec)
    mods = {}
    for name in (
        "config",
        "auth",
        "rate_limits",
        "orchestrator_client",
        "effective_config",
        "stores",
        "github_client",
        "github_ops",
        "webhooks",
        "routes",
        "app",
    ):
        spec = importlib.util.spec_from_file_location(f"gw_app.{name}", pkg_dir / f"{name}.py")
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules[f"gw_app.{name}"] = mod
        spec.loader.exec_module(mod)
        mods[name] = mod
    return mods


def _sign(body: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def test_gateway_webhook_auth_config_and_fixes() -> None:
    mods = _load_gw()
    cfg = mods["config"].load_gateway_config(
        {
            "ORCHESTRATOR_URL": "http://127.0.0.1:8080",
            "SERVICE_TOKEN": "svc-tok",
            "GITHUB_WEBHOOK_SECRET": "wh-secret-at-least-16-chars",
            "GATEWAY_SEED": "dev",
            "GATEWAY_DEV_REPOSITORY": "parinbajayebin/code-sentinel-playground:1390792507",
        }
    )
    assert cfg.dev_repository is not None
    assert cfg.dev_repository.full_name == "parinbajayebin/code-sentinel-playground"

    stores = mods["stores"].InMemoryStores()
    mods["stores"].seed_dev_stores(stores, (cfg.dev_repository.full_name, cfg.dev_repository.github_repo_id))
    github = mods["github_client"].StubGitHubClient()
    mods["github_client"].seed_dev_github(github)

    user_id = next(iter(stores.users_by_id))
    session_id = uuid4()
    stores.active_sessions[session_id] = mods["stores"].SessionRecord(
        session_id=session_id, created_at=datetime.now(UTC)
    )
    stores.session_user[session_id] = user_id
    stores.totp_users.add(user_id)

    class FakeVerifier:
        def __init__(self) -> None:
            self.aal = "aal1"

        async def verify(self, token: str):
            return mods["auth"].SupabaseClaims(
                user_id=user_id,
                session_id=session_id,
                aal=self.aal,
                amr=[{"method": "totp", "timestamp": time.time()}] if self.aal == "aal2" else [],
                providers=["email"],
                email="octo@code-sentinel.dev",
            )

    class FakeOrchestrator:
        def __init__(self) -> None:
            self.jobs: list[ReviewJobRequest] = []

        async def health(self) -> Health:
            return Health(status=HealthStatus.OK, version="1.0.0")

        async def agents_health(self):
            raise RuntimeError("offline")

        async def create_review_job(self, request: ReviewJobRequest, **_kwargs):
            self.jobs.append(request)
            job = ReviewJob(
                job_id=uuid4(),
                review_id=uuid4(),
                status=ReviewJobStatus.QUEUED,
                created_at=datetime.now(UTC),
            )
            return job, True

        async def get_review_job(self, job_id, **_kwargs):
            raise RuntimeError("unused")

        async def cancel_review_job(self, job_id, **_kwargs):
            raise RuntimeError("unused")

    verifier = FakeVerifier()
    orch = FakeOrchestrator()
    app = mods["app"].create_gateway_app(
        config=cfg,
        logger=noop_logger,
        orchestrator=orch,
        github=github,
        stores=stores,
        supabase_verifier=verifier,
    )
    client = TestClient(app)

    # 1. Healthz
    hz = client.get("/healthz")
    assert hz.status_code == 200
    assert hz.json()["status"] == "ok"

    # 2. Webhook signature verification + PR review start
    wh_payload = json.dumps(
        {
            "action": "opened",
            "repository": {"id": 1390792507, "full_name": "parinbajayebin/code-sentinel-playground"},
            "pull_request": {
                "number": 4,
                "title": "Test PR",
                "head": {"sha": "a" * 40, "ref": "feat/x"},
                "base": {"sha": "b" * 40, "ref": "main"},
            },
        }
    ).encode("utf-8")
    assert client.post("/webhooks/github", content=wh_payload).status_code == 401
    wh_ok = client.post(
        "/webhooks/github",
        content=wh_payload,
        headers={
            "X-GitHub-Event": "pull_request",
            "X-GitHub-Delivery": "deliv-100",
            "X-Hub-Signature-256": _sign(wh_payload, cfg.github_webhook_secret),
        },
    )
    assert wh_ok.status_code == 202
    assert wh_ok.json()["action"] == "review_started"
    assert len(orch.jobs) == 1

    # 3. Auth, /v1/me, MFA step-up & repository config write
    assert client.get("/v1/me").status_code == 401
    me = client.get("/v1/me", headers={"Authorization": "Bearer valid"})
    assert me.status_code == 200
    assert me.json()["userId"] == str(user_id)

    repo_id = next(iter(stores.repos_by_id))
    # aal1 rejected for MFA-enrolled user
    put_unverified = client.put(
        f"/v1/repositories/{repo_id}/config",
        headers={"Authorization": "Bearer valid"},
        json={"reviewEnabled": False},
    )
    assert put_unverified.status_code == 403
    assert put_unverified.json()["code"] == "mfa_required"

    verifier.aal = "aal2"
    put_ok = client.put(
        f"/v1/repositories/{repo_id}/config",
        headers={"Authorization": "Bearer valid"},
        json={"reviewEnabled": False},
    )
    assert put_ok.status_code == 200
    assert put_ok.json()["reviewEnabled"] is False

    # 4. Seed a suggestion and test accept -> GitHub commit
    rev = next(iter(stores.reviews_by_id.values()))
    fid = uuid4()
    sid = uuid4()
    github.pull_requests.append(
        mods["github_client"].PullRequestInfo(
            number=4,
            title="Test PR",
            state="open",
            draft=False,
            head_sha="a" * 40,
            head_ref="feat/x",
            base_sha="b" * 40,
            base_ref="main",
            updated_at=datetime.now(UTC).isoformat(),
            html_url="https://github.com/parinbajayebin/code-sentinel-playground/pull/4",
        )
    )
    github.file_contents["app.py"] = "x = 1\n"
    stores.suggestions_by_id[sid] = mods["stores"].SuggestionRecord(
        suggestion_id=sid,
        finding_id=fid,
        review_id=rev.review_id,
        repository_id=repo_id,
        agent=AgentKind.STYLE,
        rule_id="style/black",
        title="Format",
        file_path="app.py",
        line_start=1,
        line_end=1,
        kind=SuggestionKind.DETERMINISTIC,
        state=SuggestionState.PROPOSED,
        original_snippet="x = 1",
        suggested_snippet="x = 2",
        head_sha="a" * 40,
        pr_number=4,
    )
    acc = client.post(
        f"/v1/findings/{fid}/suggestion/accept",
        headers={"Authorization": "Bearer valid"},
    )
    assert acc.status_code == 200
    assert acc.json()["state"] == "accepted"
    assert github.file_contents["app.py"] == "x = 2\n"
    assert OrgRole.ADMIN.value == "admin"
    assert CombinedReport is not None and Finding is not None and Suggestion is not None
    assert AgentRunSummary is not None and AgentRunStatus is not None
    assert CodeLocation is not None and ReviewStatus is not None and ReviewSummary is not None
    assert Severity is not None and ReviewTrigger is not None
