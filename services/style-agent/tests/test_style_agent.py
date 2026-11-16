from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient

from cs_agent_kit import create_agent_app
from cs_contracts import HealthStatus
from cs_service_kit import noop_logger


def _load_style_modules():
    pkg_dir = Path(__file__).resolve().parents[1] / "app"
    pkg_spec = importlib.util.spec_from_file_location(
        "style_agent_app", pkg_dir / "__init__.py", submodule_search_locations=[str(pkg_dir)]
    )
    assert pkg_spec and pkg_spec.loader
    sys.modules["style_agent_app"] = importlib.util.module_from_spec(pkg_spec)
    loaded = {}
    for name in ("sandbox", "fragments", "findings", "agent"):
        spec = importlib.util.spec_from_file_location(f"style_agent_app.{name}", pkg_dir / f"{name}.py")
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules[f"style_agent_app.{name}"] = mod
        spec.loader.exec_module(mod)
        loaded[name] = mod
    return loaded


def test_style_agent_maps_diagnostics_and_deterministic_fix() -> None:
    mods = _load_style_modules()
    sandbox_mod = mods["sandbox"]
    agent_mod = mods["agent"]

    class FakeSandbox:
        async def run(self, files, *, timeout_ms=None):
            name = files[0].name
            return sandbox_mod.SandboxResult(
                files={
                    name: sandbox_mod.SandboxFileResult(
                        diagnostics=[
                            sandbox_mod.SandboxDiagnostic(
                                line=2,
                                column=1,
                                ruleId="eslint/no-var",
                                message="Unexpected var, use let or const instead.",
                                fixable=True,
                            )
                        ],
                        formatted="function f() {\n  var x = 1;\n}\n",
                    )
                }
            )

        async def health(self) -> HealthStatus:
            return HealthStatus.OK

    agent = agent_mod.StyleAgent(FakeSandbox())
    app = create_agent_app(
        agent=agent,
        service_token="style-tok",
        logger=noop_logger,
        health_check=agent.health,
    )
    client = TestClient(app)

    assert client.get("/healthz").json()["checks"] == {"sandbox": "ok"}

    patch = "@@ -1,3 +1,3 @@\n function f() {\n+var   x=1;;\n }\n"
    resp = client.post(
        "/v1/review",
        headers={"Authorization": "Bearer style-tok"},
        json={
            "reviewId": str(uuid4()),
            "files": [{"path": "cart.js", "language": "javascript", "patch": patch}],
        },
    )
    assert resp.status_code == 200
    findings = resp.json()["findings"]
    assert any(f["ruleId"] == "style/eslint/no-var" for f in findings)
    fmt = next(f for f in findings if f["ruleId"] == "style/prettier")
    assert fmt["suggestion"]["kind"] == "deterministic"
    assert fmt["suggestion"]["suggestedSnippet"] == "  var x = 1;"
