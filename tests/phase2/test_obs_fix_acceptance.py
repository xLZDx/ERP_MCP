"""Acceptance tests for the observer-timeout, observer-error and HTTP-status fixes.

AC1 (revised): a separate, bounded observer read timeout (default 90, >0, <=240). The refresh uses
    it only for the read phase; connect/write/pool and every phase of ready() use the short ready
    timeout, which Runtime takes from http_timeout_seconds.
AC2 (revised): CapabilityObserverUnavailable carries ``transient`` (default False). Timeouts,
    connection failures, observer 503 and 429 are transient and classify as a retryable
    CAPABILITY_OBSERVER_UNAVAILABLE; 401, 403, 422, oversized answers and contract mismatches are
    not transient and classify as a non-retryable CAPABILITY_OBSERVER_REJECTED.
AC3 (revised): HTTPMetrics records HTTPStatus members by their numeric value, rejects non-status
    values, and logs a response that started and then failed with its real status and outcome
    server_error, re-raising the exception.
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
PHASES = ("connect", "read", "write", "pool")


# --------------------------------------------------------------------------- AC1: settings


def test_ac1_observer_timeout_default_is_90(monkeypatch):
    monkeypatch.delenv("BAG_CAPABILITY_OBSERVER_TIMEOUT_SECONDS", raising=False)
    settings = Settings(_env_file=None, environment="test")
    assert settings.capability_observer_timeout_seconds == 90.0


def test_ac1_observer_timeout_reads_env_variable(monkeypatch):
    monkeypatch.setenv("BAG_CAPABILITY_OBSERVER_TIMEOUT_SECONDS", "120")
    settings = Settings(_env_file=None, environment="test")
    assert settings.capability_observer_timeout_seconds == 120.0


@pytest.mark.parametrize("value", ["240", "0.5"])
def test_ac1_observer_timeout_accepts_boundaries(monkeypatch, value):
    monkeypatch.setenv("BAG_CAPABILITY_OBSERVER_TIMEOUT_SECONDS", value)
    settings = Settings(_env_file=None, environment="test")
    assert settings.capability_observer_timeout_seconds == float(value)


@pytest.mark.parametrize("value", ["241", "300", "0", "-1"])
def test_ac1_observer_timeout_rejects_out_of_range(monkeypatch, value):
    monkeypatch.setenv("BAG_CAPABILITY_OBSERVER_TIMEOUT_SECONDS", value)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, environment="test")


# --------------------------------------------------------------------------- AC1: client timeouts


def _ok_body(request: httpx.Request) -> dict:
    body = json.loads(request.content)
    return {
        "source_id": body["source_id"],
        "request_id": body["request_id"],
        "status": "STABLE",
        "observation_id": 7,
    }


def _timeouts_seen(refresh_timeout: float, ready_timeout: float):
    """Drive one refresh POST and one ready GET; return the timeout extension of each request."""
    seen: dict[str, dict] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            seen["refresh"] = dict(request.extensions["timeout"])
            return httpx.Response(200, json=_ok_body(request))
        seen["ready"] = dict(request.extensions["timeout"])
        return httpx.Response(200, json={"status": "ready"})

    client = CapabilityObserverClient(
        base_url=OBSERVER_URL,
        token=OBSERVER_TOKEN,
        production=False,
        timeout_seconds=refresh_timeout,
        ready_timeout_seconds=ready_timeout,
        max_response_bytes=100_000,
        transport=httpx.MockTransport(handler),
    )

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


def test_ac1_refresh_read_uses_observer_timeout_other_phases_use_ready_timeout():
    seen = _timeouts_seen(refresh_timeout=90.0, ready_timeout=30.0)
    assert seen["refresh"]["read"] == 90.0
    for phase in ("connect", "write", "pool"):
        assert seen["refresh"][phase] == 30.0, phase


def test_ac1_ready_uses_ready_timeout_for_all_phases():
    seen = _timeouts_seen(refresh_timeout=90.0, ready_timeout=30.0)
    for phase in PHASES:
        assert seen["ready"][phase] == 30.0, phase


def test_ac1_timeouts_are_not_swapped():
    # Different numbers so that a swap of the two values would fail.
    seen = _timeouts_seen(refresh_timeout=240.0, ready_timeout=5.0)
    assert seen["refresh"]["read"] == 240.0
    assert seen["refresh"]["connect"] == 5.0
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
        timeout = observer._client.timeout
        assert timeout.read == 111.0
        assert timeout.connect == 17.0
        assert timeout.write == 17.0
        assert timeout.pool == 17.0
    finally:
        asyncio.run(rt.close())


# --------------------------------------------------------------------------- AC2: transient flag

SECRET_TEXT = "secret-token-xyz http://internal"


def test_ac2_transient_defaults_to_false():
    assert CapabilityObserverUnavailable(SECRET_TEXT).transient is False
    assert CapabilityObserverUnavailable(SECRET_TEXT, transient=True).transient is True


def _refresh_error(handler, *, max_response_bytes: int = 100_000) -> CapabilityObserverUnavailable:
    client = CapabilityObserverClient(
        base_url=OBSERVER_URL,
        token=OBSERVER_TOKEN,
        production=False,
        timeout_seconds=90.0,
        ready_timeout_seconds=30.0,
        max_response_bytes=max_response_bytes,
        transport=httpx.MockTransport(handler),
    )

    async def drive():
        try:
            await client.refresh(source_id="src-1", access_token=None)
        finally:
            await client.close()

    with pytest.raises(CapabilityObserverUnavailable) as info:
        asyncio.run(drive())
    return info.value


def _raise_read_timeout(request):
    raise httpx.ReadTimeout("read timed out " + SECRET_TEXT, request=request)


def _raise_connect_error(request):
    raise httpx.ConnectError("connect failed " + SECRET_TEXT, request=request)


def _status(code):
    def handler(request):
        return httpx.Response(code, json={"detail": SECRET_TEXT})

    return handler


def _oversized(request):
    body = _ok_body(request)
    body["padding"] = "x" * 20_000
    return httpx.Response(200, json=body)


def _mismatched_request_id(request):
    body = _ok_body(request)
    body["request_id"] = "00000000-0000-0000-0000-000000000001"
    return httpx.Response(200, json=body)


TRANSIENT_CASES = {
    "read_timeout": _raise_read_timeout,
    "connect_error": _raise_connect_error,
    "status_503": _status(503),
    "status_429": _status(429),
}
PERMANENT_CASES = {
    "status_401": _status(401),
    "status_403": _status(403),
    "status_422": _status(422),
    "oversized_body": _oversized,
    "mismatched_request_id": _mismatched_request_id,
}


def _assert_safe(failure):
    assert failure.safe_message
    assert "secret-token-xyz" not in failure.safe_message
    assert "http://internal" not in failure.safe_message


@pytest.mark.parametrize("case", list(TRANSIENT_CASES))
def test_ac2_transient_refresh_failure_is_retryable(case):
    exc = _refresh_error(TRANSIENT_CASES[case], max_response_bytes=10_000)
    assert exc.transient is True
    failure = classify(exc)
    assert failure.code == "CAPABILITY_OBSERVER_UNAVAILABLE"
    assert failure.category == "dependency"
    assert failure.retryable is True
    _assert_safe(failure)


@pytest.mark.parametrize("case", list(PERMANENT_CASES))
def test_ac2_permanent_refresh_failure_is_rejected(case):
    exc = _refresh_error(PERMANENT_CASES[case], max_response_bytes=10_000)
    assert exc.transient is False
    failure = classify(exc)
    assert failure.code == "CAPABILITY_OBSERVER_REJECTED"
    assert failure.category == "dependency"
    assert failure.retryable is False
    _assert_safe(failure)


def test_ac2_control_valid_answer_under_same_limit_succeeds():
    # Proves the oversized case fails because of size, not because the fixture is broken.
    def handler(request):
        return httpx.Response(200, json=_ok_body(request))

    client = CapabilityObserverClient(
        base_url=OBSERVER_URL,
        token=OBSERVER_TOKEN,
        production=False,
        timeout_seconds=90.0,
        ready_timeout_seconds=30.0,
        max_response_bytes=10_000,
        transport=httpx.MockTransport(handler),
    )

    async def drive():
        try:
            return await client.refresh(source_id="src-1", access_token=None)
        finally:
            await client.close()

    assert asyncio.run(drive())["observation_id"] == 7


@pytest.mark.parametrize(
    ("transient", "code", "retryable"),
    [(True, "CAPABILITY_OBSERVER_UNAVAILABLE", True), (False, "CAPABILITY_OBSERVER_REJECTED", False)],
)
def test_ac2_classify_direct_and_safe(transient, code, retryable):
    failure = classify(CapabilityObserverUnavailable(SECRET_TEXT, transient=transient))
    assert failure.code == code
    assert failure.category == "dependency"
    assert failure.retryable is retryable
    _assert_safe(failure)


@pytest.mark.parametrize(
    ("transient", "code", "retryable"),
    [(True, "CAPABILITY_OBSERVER_UNAVAILABLE", True), (False, "CAPABILITY_OBSERVER_REJECTED", False)],
)
def test_ac2_to_tool_error_uses_cause_payload(transient, code, retryable):
    try:
        try:
            raise CapabilityObserverUnavailable(SECRET_TEXT, transient=transient)
        except CapabilityObserverUnavailable as inner:
            raise RuntimeError("wrapper " + SECRET_TEXT) from inner
    except RuntimeError as outer:
        error = to_tool_error("some_tool", {"x": 1}, outer)
    text = str(error)
    payload = json.loads(text)["error"]
    assert payload["code"] == code
    assert payload["category"] == "dependency"
    assert payload["retryable"] is retryable
    assert "secret-token-xyz" not in text
    assert "http://internal" not in text


def test_ac2_negative_unrelated_runtime_error_is_not_observer_code():
    failure = classify(RuntimeError(SECRET_TEXT))
    assert failure.code not in {"CAPABILITY_OBSERVER_UNAVAILABLE", "CAPABILITY_OBSERVER_REJECTED"}
    assert "secret-token-xyz" not in failure.safe_message


# --------------------------------------------------------------------------- AC3: HTTP metrics


class AppFailure(Exception):
    """A plain Exception raised by the wrapped app."""


def _drive(app_status=None, raise_before_start=False, raise_after_start=False):
    async def app(scope, receive, send):
        if raise_before_start:
            raise RuntimeError("boom")
        await send({"type": "http.response.start", "status": app_status, "headers": []})
        if raise_after_start:
            raise AppFailure("boom after start")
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


def test_ac3_app_raising_after_200_start_is_server_error_and_propagates(caplog):
    caplog.set_level(logging.INFO, logger="business_ai_gateway.http")
    with pytest.raises(AppFailure):
        _drive(app_status=200, raise_after_start=True)
    record = _access_record(caplog)
    assert record["status_code"] == 200
    assert record["outcome"] == "server_error"


# --------------------------------------------------------------------------- OBS-05: refresh deadline
# Criterion: refresh has an end-to-end deadline equal to timeout_seconds. A response that trickles in
# chunks, each faster than any per-wait read timeout, must still be cut off at the deadline with a
# transient CapabilityObserverUnavailable; the same stream finishing inside the deadline succeeds.


class _SlowStream(httpx.AsyncByteStream):
    """Yield a valid observation in small chunks, sleeping ``delay`` seconds before each one."""

    def __init__(self, payload: bytes, chunks: int, delay: float):
        size = max(1, -(-len(payload) // chunks))
        self._parts = [payload[i : i + size] for i in range(0, len(payload), size)]
        self._delay = delay

    async def __aiter__(self):
        for part in self._parts:
            await asyncio.sleep(self._delay)
            yield part

    async def aclose(self) -> None:
        return None


def _slow_client(*, timeout_seconds: float, chunks: int, delay: float) -> CapabilityObserverClient:
    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.dumps(_ok_body(request)).encode()
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            stream=_SlowStream(payload, chunks, delay),
        )

    return CapabilityObserverClient(
        base_url=OBSERVER_URL,
        token=OBSERVER_TOKEN,
        production=False,
        timeout_seconds=timeout_seconds,
        ready_timeout_seconds=timeout_seconds,
        max_response_bytes=100_000,
        transport=httpx.MockTransport(handler),
    )


def test_obs05_deadline_cuts_slow_stream_and_is_retryable():
    # 20 chunks x 0.1 s = about 2 s total, deadline 0.5 s; each wait (0.1 s) is under the read limit.
    client = _slow_client(timeout_seconds=0.5, chunks=20, delay=0.1)

    async def drive():
        loop = asyncio.get_running_loop()
        started = loop.time()
        try:
            with pytest.raises(CapabilityObserverUnavailable) as info:
                await client.refresh(source_id="src-1", access_token=None)
        finally:
            await client.close()
        return info.value, loop.time() - started

    exc, elapsed = asyncio.run(drive())
    assert elapsed < 1.5, elapsed
    assert exc.transient is True
    failure = classify(exc)
    assert failure.code == "CAPABILITY_OBSERVER_UNAVAILABLE"
    assert failure.category == "dependency"
    assert failure.retryable is True


def test_obs05_deadline_control_slow_stream_within_deadline_succeeds():
    # Same slow stream shape, 4 chunks x 0.05 s = about 0.2 s total, deadline 2 s.
    client = _slow_client(timeout_seconds=2.0, chunks=4, delay=0.05)

    async def drive():
        try:
            return await client.refresh(source_id="src-1", access_token=None)
        finally:
            await client.close()

    result = asyncio.run(drive())
    assert result["status"] == "STABLE"
    assert result["observation_id"] == 7
    assert result["source_id"] == "src-1"


# --------------------------------------------------------------------------- OBS-01B: non-string status
# Criterion: an observer 200 answer whose ``status`` is a list or an object is a non-transient
# CapabilityObserverUnavailable (not TypeError) and classifies as a non-retryable
# CAPABILITY_OBSERVER_REJECTED.


def _status_value(value):
    def handler(request):
        body = _ok_body(request)
        body["status"] = value
        return httpx.Response(200, json=body)

    return handler


@pytest.mark.parametrize(
    "value",
    [["STABLE"], {"value": "STABLE"}, ["STABLE", "DRIFTED"], {}],
    ids=["list", "object", "list_two", "empty_object"],
)
def test_obs01b_non_string_status_is_rejected_not_type_error(value):
    exc = _refresh_error(_status_value(value))
    assert type(exc) is CapabilityObserverUnavailable
    assert exc.transient is False
    failure = classify(exc)
    assert failure.code == "CAPABILITY_OBSERVER_REJECTED"
    assert failure.category == "dependency"
    assert failure.retryable is False


# --------------------------------------------------------------------------- OBS-04A: cancellation
# Criterion: a cancellation (asyncio.CancelledError) after a 200 start is logged with status 200 and
# outcome "cancelled" and still propagates; a cancellation before the start is outcome "cancelled"
# with the default status 500. An Exception after the start stays server_error (test above).


def _drive_cancel(*, start_first: bool):
    async def app(scope, receive, send):
        if start_first:
            await send({"type": "http.response.start", "status": 200, "headers": []})
        raise asyncio.CancelledError()

    metrics = HTTPMetrics().bind(app)

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        return None

    scope = {"type": "http", "path": "/mcp", "method": "POST", "headers": []}

    async def run():
        try:
            await metrics(scope, receive, send)
        except asyncio.CancelledError:
            return True
        return False

    return asyncio.run(run())


def test_obs04a_cancel_after_200_start_is_cancelled_and_propagates(caplog):
    caplog.set_level(logging.INFO, logger="business_ai_gateway.http")
    propagated = _drive_cancel(start_first=True)
    assert propagated is True
    record = _access_record(caplog)
    assert record["status_code"] == 200
    assert record["outcome"] == "cancelled"


def test_obs04a_cancel_before_start_is_cancelled_with_default_500(caplog):
    caplog.set_level(logging.INFO, logger="business_ai_gateway.http")
    propagated = _drive_cancel(start_first=False)
    assert propagated is True
    record = _access_record(caplog)
    assert record["status_code"] == 500
    assert record["outcome"] == "cancelled"


# --------------------------------------------------------------------------- MINOR-A: admin path
# Criterion: AdminAPI._mutation_error maps a transient observer failure to 503
# CAPABILITY_OBSERVER_UNAVAILABLE, a non-transient one to 502 CAPABILITY_OBSERVER_REJECTED, and an
# unrelated RuntimeError still to 500 ADMIN_DEPENDENCY_FAILED.


def _admin_error(exc):
    from business_ai_gateway.admin_api import AdminAPI

    response = AdminAPI._mutation_error(exc)
    return response.status_code, json.loads(response.body)


@pytest.mark.parametrize(
    ("exc", "status", "body"),
    [
        (
            CapabilityObserverUnavailable(SECRET_TEXT, transient=True),
            503,
            {"error": "CAPABILITY_OBSERVER_UNAVAILABLE"},
        ),
        (CapabilityObserverUnavailable(), 502, {"error": "CAPABILITY_OBSERVER_REJECTED"}),
        (
            CapabilityObserverUnavailable(SECRET_TEXT, transient=False),
            502,
            {"error": "CAPABILITY_OBSERVER_REJECTED"},
        ),
        (RuntimeError(SECRET_TEXT), 500, {"error": "ADMIN_DEPENDENCY_FAILED"}),
    ],
    ids=["transient", "default", "explicit_permanent", "unrelated_runtime_error"],
)
def test_minor_a_admin_mutation_error_maps_observer_failures(exc, status, body):
    got_status, got_body = _admin_error(exc)
    assert got_status == status
    assert got_body == body


# --------------------------------------------------------------------------- OBS-04B: only CancelledError
# Criterion 1: only asyncio.CancelledError gives outcome "cancelled". SystemExit or KeyboardInterrupt
# after a 200 start is outcome "server_error" and propagates; a BaseExceptionGroup holding a
# RuntimeError and a CancelledError is "server_error".
# Criterion 2: cancelled requests are counted in
# erp_mcp_http_requests_cancelled_total{method="POST",route="/mcp"} and not in
# erp_mcp_http_requests_total; a normal 200 request is counted in erp_mcp_http_requests_total and not
# in the cancelled counter.

CANCELLED_SERIES = 'erp_mcp_http_requests_cancelled_total{method="POST",route="/mcp"}'
TOTAL_200 = 'erp_mcp_http_requests_total{method="POST",route="/mcp",status="200"}'
TOTAL_500 = 'erp_mcp_http_requests_total{method="POST",route="/mcp",status="500"}'


def _series_value(rendered: str, series: str):
    """Return the numeric value of one exact series line, or None when the series is absent."""
    for line in rendered.splitlines():
        if line.startswith(series + " "):
            return float(line[len(series) + 1 :])
    return None


def _drive_raw(metrics: HTTPMetrics):
    """Run the wrapper coroutine without an event loop so BaseExceptions surface unchanged."""

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        return None

    scope = {"type": "http", "path": "/mcp", "method": "POST", "headers": []}
    coro = metrics(scope, receive, send)
    try:
        coro.send(None)
    except StopIteration:
        return
    finally:
        coro.close()
    raise AssertionError("wrapper suspended unexpectedly")


def _app_raising_after_200(exc_factory):
    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        raise exc_factory()

    return app


@pytest.mark.parametrize("exc_type", [SystemExit, KeyboardInterrupt], ids=["system_exit", "keyboard_interrupt"])
def test_obs04b_base_exception_after_200_is_server_error_and_propagates(caplog, exc_type):
    caplog.set_level(logging.INFO, logger="business_ai_gateway.http")
    metrics = HTTPMetrics().bind(_app_raising_after_200(exc_type))
    with pytest.raises(exc_type):
        _drive_raw(metrics)
    record = _access_record(caplog)
    assert record["status_code"] == 200
    assert record["outcome"] == "server_error"
    assert _series_value(metrics.render(), CANCELLED_SERIES) in (None, 0.0)


def test_obs04b_exception_group_with_cancel_is_server_error(caplog):
    caplog.set_level(logging.INFO, logger="business_ai_gateway.http")

    def group():
        return BaseExceptionGroup("mixed", [RuntimeError("fault"), asyncio.CancelledError()])

    metrics = HTTPMetrics().bind(_app_raising_after_200(group))
    with pytest.raises(BaseExceptionGroup) as info:
        _drive_raw(metrics)
    kinds = {type(e) for e in info.value.exceptions}
    assert kinds == {RuntimeError, asyncio.CancelledError}
    record = _access_record(caplog)
    assert record["outcome"] == "server_error"
    assert _series_value(metrics.render(), CANCELLED_SERIES) in (None, 0.0)


@pytest.mark.parametrize("start_first", [True, False], ids=["after_200_start", "before_start"])
def test_obs04b_cancelled_counted_only_in_cancelled_counter(start_first):
    async def app(scope, receive, send):
        if start_first:
            await send({"type": "http.response.start", "status": 200, "headers": []})
        raise asyncio.CancelledError()

    metrics = HTTPMetrics().bind(app)
    with pytest.raises(asyncio.CancelledError):
        _drive_raw(metrics)
    rendered = metrics.render()
    assert _series_value(rendered, CANCELLED_SERIES) == 1.0
    assert _series_value(rendered, TOTAL_200) is None
    assert _series_value(rendered, TOTAL_500) is None


def test_obs04b_two_cancellations_increment_cancelled_counter_to_two():
    async def app(scope, receive, send):
        raise asyncio.CancelledError()

    metrics = HTTPMetrics().bind(app)
    for _ in range(2):
        with pytest.raises(asyncio.CancelledError):
            _drive_raw(metrics)
    assert _series_value(metrics.render(), CANCELLED_SERIES) == 2.0


def test_obs04b_normal_200_counted_in_total_not_in_cancelled():
    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    metrics = HTTPMetrics().bind(app)
    _drive_raw(metrics)
    rendered = metrics.render()
    assert _series_value(rendered, TOTAL_200) == 1.0
    assert _series_value(rendered, CANCELLED_SERIES) in (None, 0.0)


# --------------------------------------------------------------------------- OBS-02B: instance code
# Criterion 3: CapabilityObserverUnavailable carries an instance ``code``:
# CAPABILITY_OBSERVER_UNAVAILABLE when transient=True, CAPABILITY_OBSERVER_REJECTED by default and when
# transient=False.


@pytest.mark.parametrize(
    ("kwargs", "code"),
    [
        ({"transient": True}, "CAPABILITY_OBSERVER_UNAVAILABLE"),
        ({}, "CAPABILITY_OBSERVER_REJECTED"),
        ({"transient": False}, "CAPABILITY_OBSERVER_REJECTED"),
    ],
    ids=["transient", "default", "explicit_permanent"],
)
def test_obs02b_instance_code_follows_transient(kwargs, code):
    exc = CapabilityObserverUnavailable(SECRET_TEXT, **kwargs)
    assert exc.code == code
    # Default message too.
    assert CapabilityObserverUnavailable(**kwargs).code == code
