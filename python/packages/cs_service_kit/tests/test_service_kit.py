from __future__ import annotations

import io
import json

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from cs_service_kit import (
    REDACTED,
    Logger,
    check_dependency,
    configure_service_app,
    create_metrics,
    not_found,
    redact_fields,
    require_service_token,
)


def test_logger_redacts_sensitive_keys() -> None:
    buf = io.StringIO()
    log = Logger(stream=buf, base={"serviceToken": "secret-1"})
    log.info("started", {"authorization": "Bearer xyz", "nested": {"api_token": "abc"}, "ok": 1})
    line = json.loads(buf.getvalue().strip())
    assert line["serviceToken"] == REDACTED
    assert line["authorization"] == REDACTED
    assert line["nested"]["api_token"] == REDACTED
    assert line["ok"] == 1
    assert redact_fields({"cookie": "c"})["cookie"] == REDACTED


def test_service_app_request_id_auth_and_metrics() -> None:
    buf = io.StringIO()
    log = Logger(stream=buf)
    metrics = create_metrics("test-svc")
    app = FastAPI()
    configure_service_app(app, logger=log, metrics=metrics, metrics_token="metrics-secret")

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/internal", dependencies=[Depends(require_service_token("svc-secret"))])
    def internal() -> dict[str, bool]:
        return {"ok": True}

    @app.get("/missing")
    def missing() -> None:
        raise not_found("item_missing", "Item not found")

    client = TestClient(app)

    r_health = client.get("/healthz", headers={"X-Request-Id": "req-123"})
    assert r_health.status_code == 200
    assert r_health.headers["X-Request-Id"] == "req-123"

    r_unauth = client.get("/internal")
    assert r_unauth.status_code == 401
    assert r_unauth.json()["code"] == "unauthenticated"

    r_bad = client.get("/internal", headers={"Authorization": "Bearer wrong"})
    assert r_bad.status_code == 401
    assert r_bad.json()["code"] == "invalid_credentials"

    r_ok = client.get("/internal", headers={"Authorization": "Bearer svc-secret"})
    assert r_ok.status_code == 200

    r_err = client.get("/missing")
    assert r_err.status_code == 404
    assert r_err.json()["code"] == "item_missing"
    assert r_err.json()["requestId"]

    r_metrics = client.get("/metrics", headers={"Authorization": "Bearer metrics-secret"})
    assert r_metrics.status_code == 200
    assert "http_request_duration_seconds" in r_metrics.text


@pytest.mark.asyncio
async def test_check_dependency() -> None:
    async def ok_probe() -> None:
        return None

    async def failing_probe() -> None:
        raise RuntimeError("boom")

    assert await check_dependency(ok_probe, timeout_ms=200) == "ok"
    assert await check_dependency(failing_probe, timeout_ms=200) == "unavailable"
