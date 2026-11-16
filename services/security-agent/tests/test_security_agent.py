from __future__ import annotations

import importlib.util
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient

from cs_agent_kit import create_agent_app
from cs_service_kit import noop_logger

_AGENT_PATH = Path(__file__).resolve().parents[1] / "app" / "agent.py"


def _load_security_agent():
    pkg_dir = Path(__file__).resolve().parents[1] / "app"
    spec = importlib.util.spec_from_file_location(
        "sec_agent_app.agent", _AGENT_PATH, submodule_search_locations=[str(pkg_dir)]
    )
    assert spec and spec.loader
    # Register package parent so relative imports inside app/ work when testing multiple services.
    pkg_spec = importlib.util.spec_from_file_location(
        "sec_agent_app", pkg_dir / "__init__.py", submodule_search_locations=[str(pkg_dir)]
    )
    assert pkg_spec and pkg_spec.loader
    import sys

    pkg_mod = importlib.util.module_from_spec(pkg_spec)
    sys.modules["sec_agent_app"] = pkg_mod
    spec = importlib.util.spec_from_file_location("sec_agent_app.agent", _AGENT_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["sec_agent_app.agent"] = mod
    spec.loader.exec_module(mod)
    return mod.security_agent


def test_security_agent_detects_sqli_and_masks_secret() -> None:
    agent = _load_security_agent()
    app = create_agent_app(agent=agent, service_token="sec-tok", logger=noop_logger)
    client = TestClient(app)

    patch = (
        "@@ -1,2 +1,4 @@\n"
        " import sqlite3\n"
        '+AWS_ACCESS_KEY_ID = "AKIAIOSFODNN7EXAMPLE"\n'
        "+cur.execute(f\"SELECT * FROM orders WHERE user = '{uid}'\")\n"
    )
    resp = client.post(
        "/v1/review",
        headers={"Authorization": "Bearer sec-tok"},
        json={
            "reviewId": str(uuid4()),
            "files": [{"path": "orders.py", "language": "python", "patch": patch}],
        },
    )
    assert resp.status_code == 200
    findings = resp.json()["findings"]
    rule_ids = {f["ruleId"] for f in findings}
    assert "security/secret-aws-access-key" in rule_ids
    assert "security/sql-injection" in rule_ids
    for f in findings:
        assert "AKIAIOSFODNN7EXAMPLE" not in f["description"]
