"""Acceptance tests for the observer-timeout, observer-error and HTTP-status fixes.

AC1: a separate, bounded observer refresh timeout; readiness keeps the short HTTP timeout.
AC2: CapabilityObserverUnavailable is a safe, retryable dependency failure.
AC3: HTTPMetrics records HTTPStatus members by their numeric value and rejects non-status values.
Expected values come from the acceptance criteria, not from the implementation.
"""
from __future__ import annotations

import asyncio
import json
import logging
from http import HTTPStatus

import httpx
import pytest
from pydantic import ValidationError

from business_ai_gateway import runtime as runtime_module
from business_ai_gateway.capability_client import (
    CapabilityObserverClient,
    CapabilityObserverUnavailable,
)
from business_ai_gateway.observability import HTTPMetrics
from business_ai_gateway.settings import Settings
from business_ai_gateway.tool_errors import classify, to_tool_error

OBSERVER_URL = "http://observer.test"
OBSERVER_TOKEN = "observer-token-for-tests"


# --------------------------------------------------------------------------- AC1: settings


def test_ac1_observer_timeout_default_is_90(monkeypatch):
    monkeypatch.delenv("BAG_CAPABILITY_OBSERVER_TIMEOUT_SECONDS", raising=False)
    settings = Settings(_env_file=None, environment="test")
    assert settings.capability_observer_timeout_seconds == 90.0


def test_ac1_observer_timeout_reads_env_variable(monkeypatch):
    monkeypatch.setenv("BAG_CAPABILITY_OBSERVER_TIMEOUT_SECONDS", "120")
    settings = Settings(_env_file=None, environment="test")
    assert settings.capability_observer_timeout_seconds == 120.0


@pytest.mark.parametrize("value", ["300", "0.5"])
def test_ac1_observer_timeout_accepts_boundaries(monkeypatch, value):
    monkeypatch.setenv("BAG_CAPABILITY_OBSERVER_TIMEOUT_SECONDS", value)
    settings = Settings(_env_file=None, environment="test")
    assert settings.capability_observer_timeout_seconds == float(value)


@pytest.mark.parametrize("value", ["301", "0", "-1"])
def test_ac1_observer_timeout_rejects_out_of_range(monkeypatch, value):
    monkeypatch.setenv("BAG_CAPABILITY_OBSERVER_TIMEOUT_SECONDS", value)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, environment="test")


# --------------------------------------------------------------------------- AC1: client timeouts


def _timeouts_seen(refresh_timeout: float, ready_timeout: float | None):
    """Drive one refresh POST and one ready GET; return the timeout extension of each request."""
    seen: dict[str, dict] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            seen["refresh"] = dict(request.extensions["timeout"])
            body = json.loads(request.content)
            return httpx.Response(
                200,
                json={
                    "source_id": body["source_id"],
                    "request_id": body["request_id"],
                    "status": "STABLE",
                    "observation_id": 7,
                },
            )
        seen["ready"] = dict(request.extensions["timeout"])
        return httpx.Response(200, json={"status": "ready"})

    kwargs = dict(
        base_url=OBSERVER_URL,
        token=OBSERVER_TOKEN,
        production=False,
        timeout_seconds=refresh_timeout,
        max_response_bytes=100_000,
        transport=httpx.MockTransport(handler),
    )
    if ready_timeout is not None:
        kwargs["ready_timeout_seconds"] = ready_timeout
    client = CapabilityObserverClient(**kwargs)

    async def drive():
        try:
            result = await client.refresh(source_id="src-1", access_token=None)
            ready = await client.ready()
        finally:
            await client.close()
        return result, ready

    result, ready = asyncio.run(drive())
    assert result["status"] == "STABLE"
    assert ready is True
    return seen


def test_ac1_refresh_uses_observer_timeout_and_ready_uses_ready_timeout():
    seen = _timeouts_seen(refresh_timeout=90.0, ready_timeout=30.0)
    for phase in ("connect", "read", "write", "pool"):
        assert seen["refresh"][phase] == 90.0, phase
        assert seen["ready"][phase] == 30.0, phase


def test_ac1_ready_timeout_is_independent_of_refresh_timeout():
    # Different numbers so that a swap of the two values would fail.
    seen = _timeouts_seen(refresh_timeout=250.0, ready_timeout=5.0)
    assert seen["refresh"]["read"] == 250.0
    assert seen["ready"]["read"] == 5.0


def test_ac1_runtime_passes_settings_into_observer_client(monkeypatch):
    captured: dict = {}
    real_client = runtime_module.CapabilityObserverClient

    def spy(**kwargs):
        captured.update(kwargs)
        return real_client(**kwargs)

    monkeypatch.setattr(runtime_module, "CapabilityObserverClient", spy)
    settings = Settings(
        _env_file=None,
        environment="test",
        capability_observer_url=OBSERVER_URL,
        capability_observer_token=OBSERVER_TOKEN,
        capability_observer_timeout_seconds=111.0,
        http_timeout_seconds=17.0,
    )
    rt = runtime_module.Runtime(settings)
    try:
        assert captured["timeout_seconds"] == 111.0
        assert captured["ready_timeout_seconds"] == 17.0
        # The real client built by Runtime carries those values.
        observer = rt.capability_observer
        assert observer._client is not None
        assert observer._client.timeout.read == 111.0
        assert observer.ready_timeout.read == 17.0
    finally:
        asyncio.run(rt.capability_observer.close())


# --------------------------------------------------------------------------- AC2: error mapping

SECRET_TEXT = "secret-token-xyz http://internal"


def test_ac2_classify_observer_unavailable():
    failure = classify(CapabilityObserverUnavailable(SECRET_TEXT))
    assert failure.code == "CAPABILITY_OBSERVER_UNAVAILABLE"
    assert failure.category == "dependency"
    assert failure.retryable is True
    assert failure.safe_message
    assert "secret-token-xyz" not in failure.safe_message
    assert "http://internal" not in failure.safe_message


def test_ac2_to_tool_error_uses_cause_payload():
    try:
        try:
            raise CapabilityObserverUnavailable(SECRET_TEXT)
        except CapabilityObserverUnavailable as inner:
            raise RuntimeError("wrapper " + SECRET_TEXT) from inner
    except RuntimeError as outer:
        error = to_tool_error("some_tool", {"x": 1}, outer)
    text = str(error)
    payload = json.loads(text)["error"]
    assert payload["code"] == "CAPABILITY_OBSERVER_UNAVAILABLE"
    assert payload["category"] == "dependency"
    assert payload["retryable"] is True
    assert "secret-token-xyz" not in text
    assert "http://internal" not in text


def test_ac2_negative_unrelated_runtime_error_is_not_observer_code():
    failure = classify(RuntimeError(SECRET_TEXT))
    assert failure.code != "CAPABILITY_OBSERVER_UNAVAILABLE"
    assert "secret-token-xyz" not in failure.safe_message


# --------------------------------------------------------------------------- AC3: HTTP metrics


def _drive(app_status=None, raise_before_start=False):
    async def app(scope, receive, send):
        if raise_before_start:
            raise RuntimeError("boom")
        await send({"type": "http.response.start", "status": app_status, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    metrics = HTTPMetrics().bind(app)
    sent: list = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "path": "/mcp", "method": "POST", "headers": []}

    async def run():
        try:
            await metrics(scope, receive, send)
        except RuntimeError:
            if not raise_before_start:
                raise

    asyncio.run(run())
    return metrics


def _access_record(caplog) -> dict:
    lines = [
        json.loads(r.getMessage())
        for r in caplog.records
        if r.name == "business_ai_gateway.http"
    ]
    lines = [line for line in lines if line.get("event") == "http_request"]
    assert len(lines) == 1, lines
    return lines[0]


@pytest.mark.parametrize(
    ("status", "expected_code", "expected_outcome"),
    [
        (HTTPStatus.OK, 200, "success"),
        (HTTPStatus.ACCEPTED, 202, "success"),
        (404, 404, "client_error"),
    ],
)
def test_ac3_valid_status_recorded(caplog, status, expected_code, expected_outcome):
    caplog.set_level(logging.INFO, logger="business_ai_gateway.http")
    metrics = _drive(app_status=status)
    record = _access_record(caplog)
    assert record["status_code"] == expected_code
    assert type(record["status_code"]) is int
    assert record["outcome"] == expected_outcome
    rendered = metrics.render()
    assert (
        f'erp_mcp_http_requests_total{{method="POST",route="/mcp",status="{expected_code}"}} 1'
        in rendered
    )
    # An HTTPStatus member must not leak its enum name into the label.
    assert "HTTPStatus" not in rendered


@pytest.mark.parametrize("status", [True, "200", 99, 600], ids=["bool", "str", "99", "600"])
def test_ac3_invalid_status_recorded_as_500(caplog, status):
    caplog.set_level(logging.INFO, logger="business_ai_gateway.http")
    metrics = _drive(app_status=status)
    record = _access_record(caplog)
    assert record["status_code"] == 500
    assert record["outcome"] == "server_error"
    assert 'erp_mcp_http_requests_total{method="POST",route="/mcp",status="500"} 1' in metrics.render()


def test_ac3_app_raising_before_start_recorded_as_500(caplog):
    caplog.set_level(logging.INFO, logger="business_ai_gateway.http")
    metrics = _drive(raise_before_start=True)
    record = _access_record(caplog)
    assert record["status_code"] == 500
    assert record["outcome"] == "server_error"
    assert 'erp_mcp_http_requests_total{method="POST",route="/mcp",status="500"} 1' in metrics.render()
