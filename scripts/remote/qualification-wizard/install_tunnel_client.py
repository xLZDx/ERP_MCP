#!/usr/bin/env python3
"""Install the pinned OpenAI tunnel-client release into a private state directory."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath


VERSION = "v0.0.21"
ASSETS = {
    ("Windows", "AMD64"): (
        "tunnel-client-v0.0.21-windows-amd64.zip",
        "2faf80ae62b58485fcef534cd3f78cd8b82e71cb04d14c2a5c73dbb4eb6c575a",
        "tunnel-client.exe",
    ),
    ("Windows", "ARM64"): (
        "tunnel-client-v0.0.21-windows-arm64.zip",
        "6cb625dbc7a9b0e5dc62e4844bd97f421dd88ec0bd135654c66abccd0aa01a5e",
        "tunnel-client.exe",
    ),
    ("Linux", "x86_64"): (
        "tunnel-client-v0.0.21-linux-amd64.zip",
        "9e91a539e3ae1c436d499f216a1d7514b3c86cc7779032f41b2a05821d74b03a",
        "tunnel-client",
    ),
    ("Linux", "aarch64"): (
        "tunnel-client-v0.0.21-linux-arm64.zip",
        "78a5202e0737199208a0c3e8f7c123805634546b0a587b83303b973b7f56aca6",
        "tunnel-client",
    ),
}
RELEASE_URL = f"https://github.com/openai/tunnel-client/releases/download/{VERSION}/"
MAX_ARCHIVE_BYTES = 100 * 1024 * 1024
MAX_UNPACKED_BYTES = 256 * 1024 * 1024


def private_state_default() -> Path:
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local")) / "ERP_MCP/qualification"
    return Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "erp_mcp/qualification"


def fetch(url: str, destination: Path) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": "ERP-MCP-Qualification-Installer"})
    with urllib.request.urlopen(request, timeout=60) as response, destination.open("wb") as output:
        final = response.geturl()
        if not final.startswith("https://"):
            raise RuntimeError("OpenAI release download did not remain on HTTPS.")
        total = 0
        while chunk := response.read(1024 * 1024):
            total += len(chunk)
            if total > MAX_ARCHIVE_BYTES:
                raise RuntimeError("Tunnel-client archive exceeded the installer size limit.")
            output.write(chunk)


def safe_extract(archive: Path, destination: Path) -> Path:
    total = 0
    executable: Path | None = None
    with zipfile.ZipFile(archive) as bundle:
        for item in bundle.infolist():
            relative = PurePosixPath(item.filename)
            mode = item.external_attr >> 16
            if (
                relative.is_absolute()
                or ".." in relative.parts
                or any("\\" in part or ":" in part or "\x00" in part for part in relative.parts)
                or stat.S_ISLNK(mode)
            ):
                raise RuntimeError("Tunnel-client archive contains an unsafe path or symlink.")
            total += item.file_size
            if total > MAX_UNPACKED_BYTES:
                raise RuntimeError("Tunnel-client archive exceeded the unpacked size limit.")
            target = destination.joinpath(*relative.parts)
            if item.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with bundle.open(item) as source, target.open("xb") as output:
                shutil.copyfileobj(source, output)
            if target.name.casefold() == ("tunnel-client.exe" if os.name == "nt" else "tunnel-client"):
                if executable is not None:
                    raise RuntimeError("Tunnel-client archive contains multiple candidate executables.")
                executable = target
    if executable is None:
        raise RuntimeError("Tunnel-client executable was not found in the verified release archive.")
    if os.name != "nt":
        executable.chmod(executable.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return executable


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def verify_existing(root: Path, filename: str, expected_sha256: str) -> Path | None:
    """Authenticate the installed executable before it is ever run.

    Trust comes from the pinned release-archive digest compiled into this file, never from the mutable
    ``install.json``: the kept archive must hash to the pinned value and the installed executable must be
    byte-identical to the matching member of that archive.
    """
    marker = root / "install.json"
    try:
        details = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(details, dict):
        return None
    relative = details.get("executable")
    if details.get("asset") != filename or details.get("sha256") != expected_sha256 or not isinstance(relative, str):
        return None
    candidate = (root / relative).resolve()
    if root.resolve() not in candidate.parents or not candidate.is_file():
        return None
    kept_archive = root / filename
    try:
        if not kept_archive.is_file() or _file_sha256(kept_archive) != expected_sha256:
            return None
        with zipfile.ZipFile(kept_archive) as bundle:
            member = bundle.getinfo(PurePosixPath(relative).as_posix())
            if member.file_size > MAX_UNPACKED_BYTES:
                return None
            reference = hashlib.sha256()
            with bundle.open(member) as source:
                while chunk := source.read(1024 * 1024):
                    reference.update(chunk)
        if reference.hexdigest() != _file_sha256(candidate):
            return None
    except (OSError, KeyError, zipfile.BadZipFile):
        return None
    result = subprocess.run([str(candidate), "--version"], capture_output=True, text=True, timeout=20, check=False)
    return candidate if result.returncode == 0 else None


def main() -> int:
    parser = argparse.ArgumentParser(description="Install the verified OpenAI tunnel-client for this host.")
    parser.add_argument("--state-dir", type=Path, default=private_state_default())
    args = parser.parse_args()
    key = (platform.system(), platform.machine())
    asset = ASSETS.get(key)
    if asset is None:
        print(f"Unsupported tunnel-client host: {key[0]} {key[1]}", file=sys.stderr)
        return 2
    filename, expected_sha256, _binary_name = asset
    root = args.state_dir.expanduser().resolve() / "tunnel-client" / VERSION
    if root.exists():
        installed = verify_existing(root, filename, expected_sha256)
        if installed is None:
            print(f"Refusing to replace an unverified existing installation: {root}", file=sys.stderr)
            return 2
        print(f"OpenAI tunnel-client {VERSION} already installed: {installed}")
        print(f"SHA-256 verified: {expected_sha256}")
        return 0
    root.parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        root.parent.chmod(0o700)
    with tempfile.TemporaryDirectory(prefix="erp-mcp-tunnel-client-") as temporary:
        work = Path(temporary)
        archive = work / filename
        fetch(RELEASE_URL + filename, archive)
        actual = hashlib.sha256(archive.read_bytes()).hexdigest()
        if actual != expected_sha256:
            raise RuntimeError("Tunnel-client SHA-256 did not match the pinned OpenAI release digest.")
        with tempfile.TemporaryDirectory(prefix=f".{VERSION}-", dir=root.parent) as staging_name:
            staging = Path(staging_name)
            if os.name != "nt":
                staging.chmod(0o700)
            executable = safe_extract(archive, staging)
            relative = executable.relative_to(staging)
            shutil.copyfile(archive, staging / filename)  # kept so verify_existing can re-derive trust
            (staging / "install.json").write_text(
                json.dumps({"version": VERSION, "asset": filename, "sha256": actual,
                            "executable": relative.as_posix()}, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            staging.replace(root)
    installed = root.joinpath(*relative.parts)
    result = subprocess.run([str(installed), "--version"], capture_output=True, text=True, timeout=20, check=False)
    if result.returncode:
        shutil.rmtree(root, ignore_errors=True)
        raise RuntimeError("Verified tunnel-client did not pass its version smoke check.")
    print(f"Installed OpenAI tunnel-client {VERSION} to {installed}")
    print(f"SHA-256 verified: {actual}")
    print("Next: run `tunnel-client help quickstart`; no key, tunnel, or ChatGPT app was created.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, RuntimeError, subprocess.SubprocessError, zipfile.BadZipFile) as error:
        print(f"Tunnel-client installation failed: {error}", file=sys.stderr)
        raise SystemExit(2)
