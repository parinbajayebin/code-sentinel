from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient

from cs_agent_kit import create_agent_app
from cs_llm import GroqProvider, LlmClient
from cs_service_kit import noop_logger


def _load_agent():
    pkg_dir = Path(__file__).resolve().parents[1] / "app"
    pkg_spec = importlib.util.spec_from_file_location(
        "perf_agent_app", pkg_dir / "__init__.py", submodule_search_locations=[str(pkg_dir)]
    )
    assert pkg_spec and pkg_spec.loader
    sys.modules["perf_agent_app"] = importlib.util.module_from_spec(pkg_spec)
    spec = importlib.util.spec_from_file_location("perf_agent_app.agent", pkg_dir / "agent.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["perf_agent_app.agent"] = mod
    spec.loader.exec_module(mod)
    return mod.performance_agent


def test_performance_agent_llm_pass_and_503_without_llm() -> None:
    agent = _load_agent()
    client_no_llm = TestClient(create_agent_app(agent=agent, service_token="tok", logger=noop_logger))
    fail_resp = client_no_llm.post(
        "/v1/review",
        headers={"Authorization": "Bearer tok"},
        json={
            "reviewId": str(uuid4()),
            "files": [{"path": "a.py", "language": "python", "patch": "@@ -1 +1 @@\n+x=1"}],
        },
    )
    assert fail_resp.status_code == 503

    answer = {
        "findings": [
            {
                "ruleId": "n-plus-one",
                "title": "N+1 query in loop",
                "description": "Queries DB once per item.",
                "filePath": "a.py",
                "lineStart": 2,
                "lineEnd": 2,
                "severity": "warning",
                "confidence": 0.9,
                "cweId": "",
                "suggestedCode": "",
            }
        ]
    }

    async def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": json.dumps(answer)}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            },
        )

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    llm = LlmClient(
        groq=GroqProvider(api_key="gsk", model="m", client=http), max_input_tokens=5000, max_output_tokens=200
    )
    client = TestClient(create_agent_app(agent=agent, service_token="tok", logger=noop_logger, llm=llm))
    ok_resp = client.post(
        "/v1/review",
        headers={"Authorization": "Bearer tok"},
        json={
            "reviewId": str(uuid4()),
            "files": [
                {
                    "path": "a.py",
                    "language": "python",
                    "patch": "@@ -1,2 +1,2 @@\n for u in users:\n+    db.get(u)\n",
                }
            ],
            "options": {"llmProvider": "groq"},
        },
    )
    assert ok_resp.status_code == 200
    data = ok_resp.json()
    assert data["findings"][0]["ruleId"] == "performance/n-plus-one"
    assert data["findings"][0]["agent"] == "performance"
