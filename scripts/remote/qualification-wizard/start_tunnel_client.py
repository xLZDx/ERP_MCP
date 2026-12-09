#!/usr/bin/env python3
"""Interactively run the pinned OpenAI tunnel-client without saving credentials."""
from __future__ import annotations

import getpass
import ipaddress
import json
import os
import platform
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

from install_tunnel_client import ASSETS, VERSION, private_state_default, verify_existing


TUNNEL_ID = re.compile(r"tunnel_(?:[a-z0-9]{32}|[a-z0-9]{4}_[a-z0-9]{32})\Z")


def prompt_value(label: str) -> str:
    value = input(f"{label}: ").strip()
    if not value:
        raise ValueError(f"{label} is required.")
    return value


def validate_mcp_url(value: str) -> str:
    parsed = urlsplit(value)
    try:
        port = parsed.port
    except ValueError as error:
        raise ValueError("The MCP URL contains an invalid port.") from error
    hostname = (parsed.hostname or "").lower()
    loopback = hostname == "localhost"
    if not loopback and hostname:
        try:
            loopback = ipaddress.ip_address(hostname).is_loopback
        except ValueError:
            loopback = False
    secure_transport = parsed.scheme == "https" or (parsed.scheme == "http" and loopback)
    if (
        not secure_transport
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
        or (port is not None and not 1 <= port <= 65535)
        or parsed.query
        or parsed.fragment
        or "?" in value
        or "#" in value
        or not parsed.path.rstrip("/").endswith("/mcp")
    ):
        raise ValueError("Enter the ERP_MCP gateway MCP URL ending in /mcp: HTTPS is required except HTTP on localhost/loopback; no userinfo, query, or fragment.")
    return value


def runtime_executable() -> Path:
    asset = ASSETS.get((platform.system(), platform.machine()))
    if asset is None:
        raise ValueError("This operating-system and CPU combination is not supported by the pinned tunnel-client package.")
    filename, digest, _ = asset
    root = private_state_default().resolve() / "tunnel-client" / VERSION
    marker = json.loads((root / "install.json").read_text(encoding="utf-8"))
    if not isinstance(marker, dict) or marker.get("version") != VERSION:
        raise ValueError("The pinned tunnel-client is not installed. Run install_tunnel_client.py first.")
    executable = verify_existing(root, filename, digest)
    if executable is None:
        raise ValueError("The installed tunnel-client does not match the pinned release. Refusing to run it.")
    return executable


def show_redacted(lines, secret: str) -> None:
    for line in lines:
        print(line.replace(secret, "[REDACTED]"), end="", flush=True)


def print_chatgpt_handoff(tunnel_id: str) -> None:
    print("\nNext in ChatGPT web:")
    print("1. Open Plugins → + → Add custom MCP server.")
    print("2. Choose Connection: Tunnel, then select or paste this tunnel ID:")
    print(f"   {tunnel_id}")
    print("3. Do not paste the private ERP_MCP MCP URL into ChatGPT; it belongs only in this local launcher.")
    print("4. Configure the gateway's OAuth if requested, review the risk warning, and create the plugin.")
    print("5. Sign in as the accountant and call system_status, sources_list, then source_health for the approved test source only.")
    print("The tunnel-client must stay running during discovery and tool calls. Do not query business rows until test-source identity and grants are confirmed.")


def main() -> int:
    process: subprocess.Popen | None = None
    try:
        executable = runtime_executable()
        print("Step 1: in OpenAI Platform Tunnels, create or select a tunnel and associate the target ChatGPT workspace.")
        print("Creating/editing needs Tunnels Read + Manage; running/selecting needs Tunnels Read + Use.")
        print("Platform tunnel settings: https://platform.openai.com/settings/organization/tunnels")
        input("Press Enter after the tunnel exists and is associated with the target workspace. ")
        tunnel_id = prompt_value("OpenAI Platform tunnel ID")
        if not TUNNEL_ID.fullmatch(tunnel_id):
            raise ValueError("Tunnel ID format is invalid; copy the complete ID from OpenAI Platform Tunnels.")
        print("Use the reachable ERP_MCP gateway endpoint from its deployment configuration, never a 1C URL.")
        print("On this same host, the bundled gateway Compose route is http://127.0.0.1:8765/mcp; remote hosts need HTTPS.")
        mcp_url = validate_mcp_url(prompt_value("ERP_MCP gateway MCP URL"))
        print("Runtime key settings: https://platform.openai.com/settings/organization/api-keys")
        print("Create a restricted runtime key in OpenAI Platform with Tunnels Read + Use for this tunnel.")
        print("Do not use an organization admin key here. The key is hidden and will not be saved to disk.")
        if not (sys.stdin.isatty() and sys.stderr.isatty()):
            raise ValueError("An interactive terminal is required so the runtime key can be typed hidden.")
        api_key = getpass.getpass("OpenAI tunnel runtime key: ").strip()
        if not api_key or "\n" in api_key or "\r" in api_key:
            raise ValueError("A non-empty single-line runtime key is required.")
        print("\nThis will authenticate to OpenAI and route tunnel traffic to the entered ERP_MCP MCP endpoint.")
        if input("Type YES to run the connection check and start the foreground tunnel: ").strip() != "YES":
            print("Cancelled; no connection was started.")
            return 1

        inherited_allowlist = {
            "path", "systemroot", "windir", "home", "userprofile", "homedrive", "homepath",
            "temp", "tmp", "localappdata", "appdata", "pathext",
        }
        environment = {name: value for name, value in os.environ.items() if name.casefold() in inherited_allowlist}
        environment["CONTROL_PLANE_API_KEY"] = api_key
        environment["CONTROL_PLANE_TUNNEL_ID"] = tunnel_id
        environment["MCP_SERVER_URL"] = mcp_url

        print("Running tunnel-client doctor --explain …")
        doctor = subprocess.run(
            [str(executable), "doctor", "--explain"],
            env=environment,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=120,
            check=False,
        )
        show_redacted(doctor.stdout.splitlines(keepends=True), api_key)
        show_redacted(doctor.stderr.splitlines(keepends=True), api_key)
        if doctor.returncode:
            print(f"Doctor reported a problem (exit {doctor.returncode}); tunnel was not started.", file=sys.stderr)
            return doctor.returncode or 1

        print("Doctor succeeded. Starting the tunnel in the foreground; press Ctrl+C to stop.")
        process = subprocess.Popen(
            [str(executable), "run"],
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
        )
        assert process.stdout is not None
        show_redacted(process.stdout, api_key)
        result = process.wait()
        print_chatgpt_handoff(tunnel_id)
        return result
    except (EOFError, KeyboardInterrupt):
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        print("\nCancelled. No credential was written to the package or wizard journal.", file=sys.stderr)
        return 130
    except subprocess.TimeoutExpired:
        print("Tunnel-client doctor timed out; its captured output was withheld and the tunnel was not started.", file=sys.stderr)
        return 2
    except (OSError, ValueError, json.JSONDecodeError) as error:
        print(f"Tunnel setup could not start: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
