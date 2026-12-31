"""S19-03 boundary matrix: I14 / E16 (no public or indirect write route) and the token half of I1 / E17.

I14: the real ``serve_private_s16_gateway`` HTTPS listener runs on the second laptop (the test stand) with a
throwaway certificate and the default (loopback) network configuration. The same file is the program that runs
there (``--serve`` / ``--check``); the pytest test on the main machine starts it through ``teststand.py``, probes
the stand over the LAN while it runs, and judges the observations. TEST identities and in-memory ports only; no
1C, no database, no firewall, service or scheduled-task change. An unavailable stand fails the test.

Not proven by I14 here: that a deployment configures the loopback default, anything about a public tunnel or
reverse proxy host, or client redirect / SSRF behavior.

I1 (token half): a token carrying the private-writer audience is refused by the public v1 HTTP app before any tool
runs. Signing keys are generated locally; no identity provider is contacted. It does not prove 1C account rights.
"""
import asyncio
import json
import random
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TESTSTAND = Path.home() / ".claude" / "tools" / "teststand.py"
SELF = "tests/phase2/test_s19_boundary_network.py"
MARK = "S19NET "
DONE_WAIT_SECONDS = 60
DONE = b"S19-OUTSIDE-PROBES-DONE"
HOSTILE = {
    "forwarded": {"Forwarded": "for=198.51.100.7"},
    "x-forwarded-for": {"X-Forwarded-For": "198.51.100.7"},
    "x-forwarded-host": {"X-Forwarded-Host": "erp.example.invalid"},
    "x-forwarded-proto": {"X-Forwarded-Proto": "https"},
    "x-real-ip": {"X-Real-IP": "198.51.100.7"},
    "host-public-name": {"Host": "erp.example.invalid"},
    "host-localhost-name": {"Host": "localhost:{port}"},
    "host-wrong-port": {"Host": "127.0.0.1:{other}"},
    "host-lan-address": {"Host": "{lan}:{port}"},
}


def _can_connect(address, port, timeout=5.0):
    """(True, "") when a TCP connection opens, otherwise (False, exception class name)."""
    try:
        with socket.create_connection((address, port), timeout=timeout):
            return True, ""
    except OSError as error:
        return False, type(error).__name__


def _emit(kind, payload=None):
    print(MARK + kind + (" " + json.dumps(payload) if payload is not None else ""), flush=True)


# ============================================================================ program that runs on the stand
def _throwaway_certificate(folder):
    import ipaddress
    from datetime import UTC, datetime, timedelta

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    certificate = (x509.CertificateBuilder()
                   .subject_name(name).issuer_name(name).public_key(key.public_key())
                   .serial_number(x509.random_serial_number())
                   .not_valid_before(datetime.now(UTC) - timedelta(minutes=5))
                   .not_valid_after(datetime.now(UTC) + timedelta(minutes=30))
                   .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
                   .add_extension(x509.SubjectAlternativeName(
                       [x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
                   .sign(key, hashes.SHA256()))
    cert_path, key_path = Path(folder) / "cert.pem", Path(folder) / "key.pem"
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    return str(cert_path), str(key_path)


def _own_listeners(port):
    """Local addresses on which this process listens on `port`, from the operating system's socket table."""
    import os

    table = subprocess.run(["netstat", "-ano"], capture_output=True, text=True, errors="replace",
                           timeout=60, check=True).stdout
    found = []
    for line in table.splitlines():
        fields = line.split()
        if (len(fields) == 5 and fields[0] == "TCP" and fields[2] in ("0.0.0.0:0", "[::]:0")
                and fields[1].endswith(f":{port}") and fields[4] == str(os.getpid())):
            found.append(fields[1])
    return found


async def _serve(lan, port):
    import tempfile
    from dataclasses import replace
    from datetime import UTC, datetime, timedelta
    from uuid import UUID

    import httpx
    import uvicorn
    from s16_helpers import build_env

    from erp_mcp_s16.ingress import PrivateNetworkConfig
    from erp_mcp_s16.private_gateway import create_private_s16_gateway_app, serve_private_s16_gateway

    env = build_env()
    counters = {"authenticate": 0, "change_service": 0, "approval_service": 0}

    class Counting:
        def __init__(self, inner, key):
            self._inner, self._key = inner, key

        def __getattr__(self, name):
            value = getattr(self._inner, name)
            if not callable(value):
                return value

            def counted(*args, **kwargs):
                counters[self._key] += 1
                return value(*args, **kwargs)
            return counted

    class Authenticator:
        def authenticate(self, _scope, headers):
            counters["authenticate"] += 1
            now = datetime.now(UTC)
            if headers.get("authorization") == "Bearer s19-requester":
                return replace(env.requester, expires_at=now + timedelta(hours=1))
            if headers.get("authorization") == "Bearer s19-approver":
                principal = replace(env.session.principal, expires_at=now + timedelta(minutes=10))
                return replace(env.session, principal=principal, created_at=now, last_seen_at=now,
                               idle_expires_at=now + timedelta(minutes=5), expires_at=now + timedelta(minutes=10))
            return None

        def reauthenticate(self, *_args, **_kwargs):
            return None

    class CurrentClock:
        def now(self):
            return datetime.now(UTC)

    config = PrivateNetworkConfig(origin=f"https://127.0.0.1:{port}")
    app = create_private_s16_gateway_app(
        change_service=Counting(env.change_service, "change_service"),
        approval_service=Counting(env.approval_service, "approval_service"),
        request_authenticator=Authenticator(), approver_session_authenticator=Authenticator(),
        config=config, clock=CurrentClock())       # the running time, so the approver session is current

    captured = []
    original = uvicorn.Server

    class Captured(original):
        def __init__(self, server_config):
            super().__init__(server_config)
            captured.append(self)

    uvicorn.Server = Captured
    control = socket.socket()
    out = {}
    with tempfile.TemporaryDirectory() as folder:
        cert, key = _throwaway_certificate(folder)
        task = asyncio.create_task(serve_private_s16_gateway(
            app, config=config, certificate_file=cert, private_key_file=key))
        try:
            for _ in range(400):
                if captured and captured[0].started:
                    break
                if task.done():
                    task.result()
                await asyncio.sleep(0.05)
            if not (captured and captured[0].started):
                raise RuntimeError("listener did not start")

            # a plain wildcard listener from the same interpreter: does the LAN reach such a socket at all?
            control.bind(("0.0.0.0", port + 1))
            control.listen(16)

            outside_done = threading.Event()

            def accept_forever():
                while True:
                    try:
                        peer = control.accept()[0]
                    except OSError:
                        return
                    with peer:
                        peer.settimeout(10)
                        try:
                            if peer.recv(64) == DONE:
                                outside_done.set()
                        except OSError:
                            pass
            threading.Thread(target=accept_forever, daemon=True).start()

            trust = ssl.create_default_context(cafile=cert)
            async with httpx.AsyncClient(base_url=config.origin, verify=trust, trust_env=False,
                                         timeout=20) as client:
                headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json",
                           "Authorization": "Bearer s19-requester"}
                opened = await client.post("/mcp", headers=headers, json={
                    "jsonrpc": "2.0", "id": 1, "method": "initialize",
                    "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                               "clientInfo": {"name": "s19", "version": "1"}}})
                out["initialize_status"] = opened.status_code
                headers["mcp-session-id"] = opened.headers.get("mcp-session-id", "")
                call = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                        "params": {"name": "status", "arguments": {"change_id": str(UUID(int=0))}}}

                async def positive():
                    before = counters["change_service"]
                    reply = await client.post("/mcp", headers=headers, json=call)
                    return {"status": reply.status_code, "has_result": "result" in reply.json(),
                            "downstream_calls": counters["change_service"] - before}

                out["positive_before"] = await positive()
                approver = {"Authorization": "Bearer s19-approver"}
                before = counters["authenticate"]
                normal = await client.get("/approval/s16.css", headers=approver)
                out["approval_normal"] = {"status": normal.status_code,
                                          "authenticate_calls": counters["authenticate"] - before}
                out["hostile"] = {}
                for label, extra in HOSTILE.items():
                    before = dict(counters)
                    extra = {k: v.format(port=port, other=port + 1, lan=lan) for k, v in extra.items()}
                    reply = await client.post("/mcp", headers={**headers, **extra}, json=call)
                    approval = await client.get("/approval/s16.css", headers={**approver, **extra})
                    out["hostile"][label] = {
                        "status": reply.status_code, "code": reply.json().get("error", {}).get("code"),
                        "approval_status": approval.status_code,
                        "calls": {k: counters[k] - before[k] for k in counters}}

                out["listeners"] = _own_listeners(port)
                out["self_lan_port"] = _can_connect(lan, port)
                out["self_lan_control"] = _can_connect(lan, port + 1)
                _emit("READY")
                # handshake: the listener stays up until the other host says its probes are finished
                out["outside_done"] = await asyncio.to_thread(outside_done.wait, DONE_WAIT_SECONDS)
                out["positive_after_probes"] = await positive()
        finally:
            if captured:
                captured[0].should_exit = True
            await asyncio.wait_for(task, 30)
            control.close()
            uvicorn.Server = original
    out["listeners_after_shutdown"] = _own_listeners(port)
    out["loopback_after_shutdown"] = _can_connect("127.0.0.1", port)
    _emit("RESULT", out)


def _check(port):
    """A separate process after the listener run: nothing may still listen on the port."""
    table = subprocess.run(["netstat", "-ano"], capture_output=True, text=True, errors="replace",
                           timeout=60, check=True).stdout
    left = [line.split()[1] for line in table.splitlines()
            if len(line.split()) == 5 and line.split()[0] == "TCP" and line.split()[2] in ("0.0.0.0:0", "[::]:0")
            and line.split()[1].rsplit(":", 1)[-1] in (str(port), str(port + 1))]
    _emit("LEFT", {"listeners": left})


# ============================================================================ pytest, main machine
def _redact(text):
    """No LAN address and no user profile path in output or assertion messages."""
    for home in (str(Path.home()), Path.home().as_posix(), str(Path.home()).replace("\\", "\\\\")):
        text = text.replace(home, "~")
    return re.sub(r"\b(?!127\.0\.0\.1\b|0\.0\.0\.0\b)\d{1,3}(?:\.\d{1,3}){3}\b", "<addr>", text)


def _stand_address():
    assert TESTSTAND.is_file(), "NOT_RUN: teststand.py is not installed"
    done = subprocess.run([sys.executable, str(TESTSTAND), "status"], capture_output=True, text=True,
                          errors="replace", timeout=180)
    found = re.search(r"^host\s*:\s*\S+ via (\d+\.\d+\.\d+\.\d+)\s*$", done.stdout, re.MULTILINE)
    assert done.returncode == 0 and found, "NOT_RUN: the test stand is unavailable"
    return found.group(1)


def _stand_run(arguments, on_line):
    proc = subprocess.Popen(
        [sys.executable, "-u", str(TESTSTAND), "run", str(ROOT), "--timeout", "240", "--",
         "python", SELF, *arguments],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
    watchdog = threading.Timer(600, proc.kill)
    watchdog.start()
    lines = []
    try:
        for line in proc.stdout:
            lines.append(line.rstrip("\n"))
            on_line(lines[-1])
        proc.wait(timeout=60)
    finally:
        watchdog.cancel()
        if proc.poll() is None:
            proc.kill()
    tail = _redact("\n".join(lines[-30:]))
    evidence = [re.search(r"^TESTSTAND (run=\S+) .*?(exit=\S+) .*?(elapsed=\S+)", line) for line in lines]
    evidence = [" ".join(found.groups()) for found in evidence if found]
    if not (proc.returncode == 0 and evidence and " exit=0 " in evidence[-1] + " "):
        raise AssertionError(tail)           # explicit: assertion rewriting would print the command line
    print("\nTESTSTAND " + evidence[-1])
    return lines, tail


def _payload(lines, kind, tail):
    found = [line for line in lines if line.startswith(MARK + kind + " ")]
    assert len(found) == 1, tail
    return json.loads(found[0][len(MARK + kind) + 1:])


def test_i14_private_listener_is_local_only_and_refuses_relayed_requests():
    import pytest                            # not at module level: the stand's environment has no pytest

    failures, port = [], random.randrange(42000, 47000, 2)
    # every exception is redacted and reported without a traceback, which would show the address and local paths;
    # the first failure stays first and the cleanup result is added to it
    try:
        _listener_scenario(port)
    except BaseException as error:  # noqa: BLE001
        failures.append(f"{type(error).__name__}: {_redact(str(error))}")
    try:
        checked, checked_tail = _stand_run(["--check", str(port)], lambda _line: None)
        left = _payload(checked, "LEFT", checked_tail)
        assert left == {"listeners": []}, left
    except BaseException as error:  # noqa: BLE001
        failures.append(f"cleanup check: {type(error).__name__}: {_redact(str(error))}")
    if failures:                             # raised outside the except blocks, so nothing is chained
        pytest.fail("\n".join(failures), pytrace=False)


def _listener_scenario(port):
    lan = _stand_address()
    outside = {}

    def on_line(line):
        if line != MARK + "READY":
            return
        outside["ssh_before"] = _can_connect(lan, 22)
        outside["private_port"] = _can_connect(lan, port)
        outside["control_port"] = _can_connect(lan, port + 1)
        outside["ssh_after"] = _can_connect(lan, 22)
        try:                                 # release the stand only after every probe has returned
            with socket.create_connection((lan, port + 1), timeout=10) as handshake:
                handshake.sendall(DONE)
        except OSError:
            pass                             # seen["outside_done"] is then False and the assertion says so

    lines, tail = _stand_run(["--serve", lan, str(port)], on_line)
    seen = _payload(lines, "RESULT", tail)
    print("S19 I14 from the main machine:", outside)
    print("S19 I14 on the stand:", _redact(json.dumps(seen, sort_keys=True)))

    # the listener answers on the stand, both before and after the outside probes were made
    answered = {"status": 200, "has_result": True, "downstream_calls": 1}
    assert seen["initialize_status"] == 200, seen
    assert seen["positive_before"] == answered, seen
    assert seen["positive_after_probes"] == answered, seen
    # The order is causal, not timed: the probes start when READY is read, and the stand keeps listening until it
    # receives the handshake that is sent after the last probe returned. A missing handshake fails here.
    assert seen["outside_done"] is True, (outside, tail)
    # an ordinary approval request (approver session, no relay header) is served, so the 400s below are refusals
    assert seen["approval_normal"] == {"status": 200, "authenticate_calls": 2}, seen["approval_normal"]
    # the host is reachable at that moment, a wildcard socket there is reachable, the private port is not
    assert outside["ssh_before"][0] is True and outside["ssh_after"][0] is True, outside
    assert outside["control_port"][0] is True, outside
    assert outside["private_port"][0] is False, outside
    # independent of any firewall: the socket table shows loopback only, and the stand itself is refused on
    # its LAN address while a wildcard socket on that same address answers
    assert seen["listeners"] == [f"127.0.0.1:{port}"], seen["listeners"]
    assert seen["self_lan_control"][0] is True, seen
    assert seen["self_lan_port"][0] is False, seen
    # relayed or foreign-host requests are refused with nothing called downstream (400 and SCHEMA_INVALID are
    # the ingress's own fixed answer; no contract document gives them)
    assert set(seen["hostile"]) == set(HOSTILE)
    for label, got in seen["hostile"].items():
        assert (got["status"], got["code"], got["approval_status"]) == (400, "SCHEMA_INVALID", 400), (label, got)
        assert got["calls"] == {"authenticate": 0, "change_service": 0, "approval_service": 0}, (label, got)
    # it ended by itself and left no listener
    assert seen["listeners_after_shutdown"] == [] and seen["loopback_after_shutdown"][0] is False, seen


def test_i14_public_v1_surface_has_no_write_tool_and_no_s16_tool():
    from types import SimpleNamespace

    from business_ai_gateway.server import build_mcp
    from business_ai_gateway.settings import Settings
    from erp_mcp_s16.tools import S16_TOOL_MANIFEST

    tools = asyncio.run(build_mcp(Settings(_env_file=None), SimpleNamespace()).list_tools())
    names = {tool.name for tool in tools}
    private = {spec.name for spec in S16_TOOL_MANIFEST}
    assert {"onec_read", "sources_list", "system_status"} <= names and len(private) == 5
    assert names.isdisjoint(private), names & private
    for tool in tools:
        assert tool.annotations is not None, tool.name
        assert tool.annotations.read_only_hint is True, tool.name
        assert tool.annotations.destructive_hint is False, tool.name


def test_i1_write_audience_token_is_refused_by_the_v1_app_before_any_tool_runs(monkeypatch, tmp_path):
    import importlib
    from types import SimpleNamespace

    import jwt
    from starlette.testclient import TestClient

    from business_ai_gateway.auth import PRIVATE_WRITER_AUDIENCE, PRIVATE_WRITER_SCOPE
    from tests.test_auth import make_keypair, token_for

    resource = "https://mcp.example.test/mcp"
    private_key, public_key = make_keypair()
    monkeypatch.chdir(tmp_path)          # no .env of any checkout is read
    for name, value in {"BAG_ENVIRONMENT": "test", "BAG_OAUTH_ENABLED": "true",
                        "BAG_OAUTH_ISSUER": "https://identity.example.test/",
                        "BAG_OAUTH_AUDIENCE": resource, "BAG_PUBLIC_MCP_URL": resource,
                        "BAG_OAUTH_JWKS_URL": "https://identity.example.test/jwks",
                        "BAG_OAUTH_REQUIRED_SCOPE": "onec:read"}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(jwt.PyJWKClient, "get_signing_key_from_jwt",
                        lambda _self, _token: SimpleNamespace(key=public_key))
    monkeypatch.delitem(sys.modules, "business_ai_gateway.app", raising=False)
    gateway = importlib.import_module("business_ai_gateway.app")

    ran = {"tool": 0, "audit": 0}

    async def nothing():
        return None

    async def list_allowed(_principal):
        ran["tool"] += 1
        return []

    async def write(**_kwargs):
        ran["audit"] += 1

    monkeypatch.setattr(gateway.runtime, "start", nothing)
    monkeypatch.setattr(gateway.runtime, "close", nothing)
    monkeypatch.setattr(gateway.runtime.registry, "list_allowed", list_allowed)
    monkeypatch.setattr(gateway.runtime.audit, "write", write)

    call = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "sources_list", "arguments": {}}}
    hello = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                        "clientInfo": {"name": "s19", "version": "1"}}}

    def headers(token, session=None):
        value = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json",
                 "Authorization": "Bearer " + token}
        return {**value, "mcp-session-id": session} if session else value

    read = token_for(private_key)
    scopes = f"onec:read {PRIVATE_WRITER_SCOPE}"
    write_tokens = {
        "writer audience only": token_for(private_key, aud=PRIVATE_WRITER_AUDIENCE, scope=scopes),
        "writer and read audiences": token_for(private_key, aud=[resource, PRIVATE_WRITER_AUDIENCE],
                                               scope=scopes),
    }
    with TestClient(gateway.app, base_url="https://mcp.example.test") as client:
        opened = client.post("/mcp", headers=headers(read), json=hello)
        assert opened.status_code == 200, opened.text
        session = opened.headers["mcp-session-id"]
        for label, token in write_tokens.items():
            for body, sid in ((hello, None), (call, session)):
                refused = client.post("/mcp", headers=headers(token, sid), json=body)
                assert refused.status_code == 401, (label, refused.status_code, refused.text)
        assert ran == {"tool": 0, "audit": 0}
        # positive twin: the same request with a read token reaches the tool
        answered = client.post("/mcp", headers=headers(read, session), json=call)
        assert answered.status_code == 200 and answered.json()["result"]["isError"] is False, answered.text
        assert ran == {"tool": 1, "audit": 1}


if __name__ == "__main__":
    sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests" / "phase2")]
    if sys.argv[1] == "--serve":
        asyncio.run(_serve(sys.argv[2], int(sys.argv[3])))
    elif sys.argv[1] == "--check":
        _check(int(sys.argv[2]))
    else:
        raise SystemExit("unknown mode")
