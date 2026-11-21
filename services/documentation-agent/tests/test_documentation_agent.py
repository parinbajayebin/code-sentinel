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
        "doc_agent_app", pkg_dir / "__init__.py", submodule_search_locations=[str(pkg_dir)]
    )
    assert pkg_spec and pkg_spec.loader
    sys.modules["doc_agent_app"] = importlib.util.module_from_spec(pkg_spec)
    spec = importlib.util.spec_from_file_location("doc_agent_app.agent", pkg_dir / "agent.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["doc_agent_app.agent"] = mod
    spec.loader.exec_module(mod)
    return mod.documentation_agent


def test_documentation_agent_filters_off_topic_and_forces_info() -> None:
    agent = _load_agent()
    answer = {
        "findings": [
            {
                "ruleId": "documentation/missing-docstring",
                "title": "Missing docstring",
                "description": "Add docstring.",
                "filePath": "a.py",
                "lineStart": 1,
                "lineEnd": 1,
                "severity": "critical",
                "confidence": 0.9,
                "cweId": "",
                "suggestedCode": "",
            },
            {
                "ruleId": "documentation/some-security-thing",
                "title": "Off topic",
                "description": "Should be dropped.",
                "filePath": "a.py",
                "lineStart": 1,
                "lineEnd": 1,
                "severity": "warning",
                "confidence": 0.9,
                "cweId": "",
                "suggestedCode": "",
            },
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
    resp = client.post(
        "/v1/review",
        headers={"Authorization": "Bearer tok"},
        json={
            "reviewId": str(uuid4()),
            "files": [{"path": "a.py", "language": "python", "patch": "@@ -1 +1 @@\n+def compute(x):\n"}],
            "options": {"llmProvider": "groq"},
        },
    )
    assert resp.status_code == 200
    findings = resp.json()["findings"]
    assert len(findings) == 1
    assert findings[0]["ruleId"] == "documentation/missing-docstring"
    assert findings[0]["severity"] == "info"
