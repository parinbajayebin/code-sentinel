from __future__ import annotations

import asyncio
import hashlib
import hmac
import importlib.util
import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from cs_agent_kit import create_agent_app
from cs_contracts import AgentKind
from cs_llm import GroqProvider, LlmClient, load_llm_limits
from cs_service_kit import noop_logger

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_service(alias: str, rel_dir: str, module_names: tuple[str, ...]) -> dict[str, Any]:
    pkg_dir = _REPO_ROOT / rel_dir / "app"
    pkg_spec = importlib.util.spec_from_file_location(
        alias, pkg_dir / "__init__.py", submodule_search_locations=[str(pkg_dir)]
    )
    assert pkg_spec and pkg_spec.loader
    sys.modules[alias] = importlib.util.module_from_spec(pkg_spec)
    loaded: dict[str, Any] = {}
    for name in module_names:
        spec = importlib.util.spec_from_file_location(f"{alias}.{name}", pkg_dir / f"{name}.py")
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules[f"{alias}.{name}"] = mod
        spec.loader.exec_module(mod)
        loaded[name] = mod
    return loaded


def _sign(body: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


@pytest.mark.asyncio
async def test_e2e_webhook_through_gateway_orchestrator_and_agents() -> None:
    svc_token = "e2e-shared-service-token"
    wh_secret = "e2e-webhook-secret-16-chars"

    sec_mods = _load_service("e2e_sec", "services/security-agent", ("rules", "agent"))
    perf_mods = _load_service("e2e_perf", "services/performance-agent", ("agent",))
    orch_mods = _load_service(
        "e2e_orch",
        "services/orchestrator",
        ("config", "agents", "budget", "aggregation", "context", "graph", "jobs", "metrics", "app"),
    )
    gw_mods = _load_service(
        "e2e_gw",
        "services/gateway",
        (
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
        ),
    )

    async def _mock_sec_groq(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": json.dumps({"findings": []})}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 5},
            },
        )

    sec_llm = LlmClient(
        groq=GroqProvider(
            api_key="gsk-test",
            model="llama-3.3-70b-versatile",
            client=httpx.AsyncClient(transport=httpx.MockTransport(_mock_sec_groq)),
        ),
        max_input_tokens=5000,
        max_output_tokens=500,
    )
    sec_app: FastAPI = create_agent_app(
        agent=sec_mods["agent"].security_agent,
        service_token=svc_token,
        logger=noop_logger,
        llm=sec_llm,
    )

    async def _mock_perf_groq(_req: httpx.Request) -> httpx.Response:
        answer = {
            "findings": [
                {
                    "ruleId": "n-plus-one",
                    "title": "N+1 database query in retry loop",
                    "description": "Queries database on each item in users loop.",
                    "filePath": "payments/retry_queue.py",
                    "lineStart": 2,
                    "lineEnd": 3,
                    "severity": "warning",
                    "confidence": 0.91,
                    "cweId": "",
                    "suggestedCode": "    rows = cur.fetch_all(users)",
                }
            ]
        }
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": json.dumps(answer)}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 42, "completion_tokens": 18},
            },
        )

    perf_llm = LlmClient(
        groq=GroqProvider(
            api_key="gsk-test",
            model="llama-3.3-70b-versatile",
            client=httpx.AsyncClient(transport=httpx.MockTransport(_mock_perf_groq)),
        ),
        max_input_tokens=5000,
        max_output_tokens=500,
    )
    perf_app: FastAPI = create_agent_app(
        agent=perf_mods["agent"].performance_agent,
        service_token=svc_token,
        logger=noop_logger,
        llm=perf_llm,
    )

    sec_http = httpx.AsyncClient(transport=httpx.ASGITransport(app=sec_app), base_url="http://sec.local")
    perf_http = httpx.AsyncClient(transport=httpx.ASGITransport(app=perf_app), base_url="http://perf.local")
    clients = {
        AgentKind.SECURITY: orch_mods["agents"].AgentClient(
            agent=AgentKind.SECURITY,
            base_url="http://sec.local",
            timeout_ms=10_000,
            service_token=svc_token,
            client=sec_http,
        ),
        AgentKind.PERFORMANCE: orch_mods["agents"].AgentClient(
            agent=AgentKind.PERFORMANCE,
            base_url="http://perf.local",
            timeout_ms=10_000,
            service_token=svc_token,
            client=perf_http,
        ),
    }
    llm_limits = load_llm_limits({"GROQ_API_KEY": "gsk-test"})
    llm_routing = orch_mods["budget"].create_llm_routing(llm_limits, 45_000)
    run_graph = orch_mods["graph"].build_review_graph(clients=clients, routing=llm_routing)
    orch_store = orch_mods["jobs"].InMemoryJobStore()
    orch_controller = orch_mods["jobs"].ReviewJobController(
        run=run_graph, store=orch_store, logger=noop_logger
    )
    orch_app: FastAPI = orch_mods["app"].create_orchestrator_app(
        service_token=svc_token,
        logger=noop_logger,
        controller=orch_controller,
        clients=clients,
    )

    orch_http = httpx.AsyncClient(transport=httpx.ASGITransport(app=orch_app), base_url="http://orch.local")
    orch_client = gw_mods["orchestrator_client"].OrchestratorClient(
        base_url="http://orch.local",
        service_token=svc_token,
        timeout_ms=10_000,
        client=orch_http,
    )

    gw_cfg = gw_mods["config"].load_gateway_config(
        {
            "ORCHESTRATOR_URL": "http://orch.local",
            "SERVICE_TOKEN": svc_token,
            "GITHUB_WEBHOOK_SECRET": wh_secret,
            "GATEWAY_SEED": "dev",
            "GATEWAY_DEV_REPOSITORY": "parinbajayebin/code-sentinel-playground:1390792507",
        }
    )
    gw_stores = gw_mods["stores"].InMemoryStores()
    gw_mods["stores"].seed_dev_stores(gw_stores, ("parinbajayebin/code-sentinel-playground", 1390792507))
    github = gw_mods["github_client"].StubGitHubClient()
    github.pull_request_files = [
        gw_mods["github_client"].PullRequestFile(
            filename="payments/retry_queue.py",
            status="modified",
            patch=(
                "@@ -1,2 +1,5 @@\n"
                " def retry(users):\n"
                "+    for u in users:\n"
                "+        cur.execute(f'SELECT * FROM t WHERE u={u}')\n"
                '+    AWS_ACCESS_KEY_ID = "AKIAIOSFODNN7EXAMPLE"\n'
                "     return True\n"
            ),
        ),
        gw_mods["github_client"].PullRequestFile(
            filename="package-lock.json", status="modified", patch="@@ -1 +1 @@\n+{}\n"
        ),
        gw_mods["github_client"].PullRequestFile(filename="logo.png", status="added"),
    ]

    user_id = next(iter(gw_stores.users_by_id))
    session_id = uuid4()
    gw_stores.active_sessions[session_id] = gw_mods["stores"].SessionRecord(
        session_id=session_id, created_at=datetime.now(UTC)
    )
    gw_stores.session_user[session_id] = user_id

    class _Verifier:
        async def verify(self, token: str):
            return gw_mods["auth"].SupabaseClaims(
                user_id=user_id,
                session_id=session_id,
                aal="aal1",
                amr=[{"method": "password", "timestamp": time.time()}],
                providers=["github"],
                email="parin@code-sentinel.dev",
            )

    publisher = gw_mods["github_ops"].ReviewPublisher(
        github=github,
        orchestrator=orch_client,
        logger=noop_logger,
        stores=gw_stores,
        poll_interval_s=0.02,
        timeout_s=5.0,
    )
    gw_app: FastAPI = gw_mods["app"].create_gateway_app(
        config=gw_cfg,
        logger=noop_logger,
        orchestrator=orch_client,
        github=github,
        stores=gw_stores,
        supabase_verifier=_Verifier(),
        publisher=publisher,
    )

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=gw_app), base_url="http://gw.local"
        ) as gw:
            wh_body = json.dumps(
                {
                    "action": "opened",
                    "repository": {
                        "id": 1390792507,
                        "full_name": "parinbajayebin/code-sentinel-playground",
                    },
                    "pull_request": {
                        "number": 4,
                        "title": "Add retry queue query",
                        "head": {"sha": "c" * 40, "ref": "feat/retry"},
                        "base": {"sha": "d" * 40, "ref": "main"},
                    },
                }
            ).encode("utf-8")

            wh_resp = await gw.post(
                "/webhooks/github",
                content=wh_body,
                headers={
                    "X-GitHub-Event": "pull_request",
                    "X-GitHub-Delivery": "e2e-deliv-1",
                    "X-Hub-Signature-256": _sign(wh_body, wh_secret),
                },
            )
            assert wh_resp.status_code == 202
            wh_json = wh_resp.json()
            assert wh_json["action"] == "review_started"
            review_id = wh_json["reviewId"]

            # Wait for background ReviewPublisher + orchestrator LangGraph pipeline
            completed_run: dict[str, Any] | None = None
            for _ in range(80):
                completed_run = next((r for r in github.check_runs if r.get("status") == "completed"), None)
                if completed_run is not None:
                    break
                await asyncio.sleep(0.03)

            assert completed_run is not None
            assert completed_run["conclusion"] == "failure"
            output = completed_run["output"]
            assert output is not None
            assert "AKIAIOSFODNN7EXAMPLE" not in output.summary

            assert len(github.reviews) == 1
            inline_bodies = [c.body for c in github.reviews[0]["comments"]]
            assert any("security/sql-injection" in b for b in inline_bodies), inline_bodies
            assert any("performance/n-plus-one" in b for b in inline_bodies), inline_bodies
            assert any("```suggestion" in b for b in inline_bodies), inline_bodies
            assert all("AKIAIOSFODNN7EXAMPLE" not in b for b in inline_bodies)

            # Verify orchestrator job & gateway list/detail wire parity
            agents_resp = await orch_http.get(
                "/internal/v1/agents/health",
                headers={"Authorization": f"Bearer {svc_token}"},
            )
            assert agents_resp.status_code == 200
            health_map = {entry["agent"]: entry["status"] for entry in agents_resp.json()["agents"]}
            assert health_map["security"] == "ok"
            assert health_map["performance"] == "ok"

            rev_list = await gw.get("/v1/reviews", headers={"Authorization": "Bearer valid"})
            assert rev_list.status_code == 200
            items = rev_list.json()["items"]
            assert any(
                item["reviewId"] == review_id and item.get("checkConclusion") == "fail" for item in items
            )

            rev_detail = await gw.get(f"/v1/reviews/{review_id}", headers={"Authorization": "Bearer valid"})
            assert rev_detail.status_code == 200
            assert rev_detail.json()["reviewId"] == review_id
            assert rev_detail.json()["checkConclusion"] == "fail"
    finally:
        await sec_http.aclose()
        await perf_http.aclose()
        await orch_http.aclose()
