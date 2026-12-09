#!/usr/bin/env python3
"""Build separate Windows ZIP and Linux tar.gz qualification packages."""
from __future__ import annotations

import argparse
import hashlib
import io
import os
import subprocess
import tarfile
import zipfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "dist" / "remote-qualification"
COMMON = Path("scripts/remote/qualification_wizard.py")
COMPOSE = Path("scripts/remote/qualification-wizard/compose.dependencies.yml")
GATEWAY_COMPOSE = Path("scripts/remote/qualification-wizard/compose.gateway.yml")
README = Path("scripts/remote/qualification-wizard/README.md")
WINDOWS = Path("scripts/remote/qualification-wizard/windows/install.ps1")
LINUX = Path("scripts/remote/qualification-wizard/linux/install.sh")
TUNNEL_INSTALLER = Path("scripts/remote/qualification-wizard/install_tunnel_client.py")
TUNNEL_LAUNCHER = Path("scripts/remote/qualification-wizard/start_tunnel_client.py")
RUNTIME_ROOTS = (
    Path("Dockerfile"),
    Path("requirements-runtime.lock"),
    Path("src/business_ai_gateway"),
    Path("src/erp_mcp_s15"),
    Path("db"),
    Path("scripts/migrate.py"),
    Path("LICENSE"),
    Path("vendor/UPSTREAMS.md"),
)
FORBIDDEN_SUFFIXES = {
    ".1cd", ".dt", ".db", ".sqlite", ".sqlite3", ".bak", ".env", ".pem",
    ".key", ".crt", ".cer", ".p8", ".p12", ".pfx", ".p7b", ".jks",
}
MAX_SOURCE_FILE_BYTES = 64 * 1024 * 1024
MAX_SOURCE_BUNDLE_BYTES = 512 * 1024 * 1024


def runtime_source_files() -> dict[Path, bytes]:
    """Bundle only tracked gateway build inputs, never local data or credentials."""
    result = subprocess.run(
        ["git", "ls-files", "-z", "--", *(str(root) for root in RUNTIME_ROOTS)],
        cwd=ROOT,
        capture_output=True,
        check=True,
    )
    names = [os.fsdecode(name) for name in result.stdout.split(b"\0") if name]
    required = {"Dockerfile", "requirements-runtime.lock", "LICENSE", "vendor/UPSTREAMS.md"}
    if not required.issubset(names):
        raise RuntimeError("Gateway runtime package is missing a required tracked build input.")
    files: dict[Path, bytes] = {}
    manifest: list[str] = []
    total_bytes = 0
    for name in names:
        source = ROOT / name
        if source.suffix.lower() in FORBIDDEN_SUFFIXES or source.is_symlink() or not source.is_file():
            raise RuntimeError(f"Refusing unsafe runtime package input: {name}")
        size = source.stat().st_size
        total_bytes += size
        if size > MAX_SOURCE_FILE_BYTES or total_bytes > MAX_SOURCE_BUNDLE_BYTES:
            raise RuntimeError(f"Refusing oversized runtime package input: {name}")
        content = source.read_bytes()
        files[Path("runtime") / name] = content
        manifest.append(f"{hashlib.sha256(content).hexdigest()}  {name}")
    files[Path("runtime/SOURCE_MANIFEST.sha256")] = ("\n".join(manifest) + "\n").encode("ascii")
    return files


def package_files(launcher: Path) -> dict[Path, bytes]:
    files = {
        COMMON: (ROOT / COMMON).read_bytes(),
        COMPOSE: (ROOT / COMPOSE).read_bytes(),
        GATEWAY_COMPOSE: (ROOT / GATEWAY_COMPOSE).read_bytes(),
        README: (ROOT / README).read_bytes(),
        launcher: (ROOT / launcher).read_bytes(),
        Path("install_tunnel_client.py"): (ROOT / TUNNEL_INSTALLER).read_bytes(),
        Path("start_tunnel_client.py"): (ROOT / TUNNEL_LAUNCHER).read_bytes(),
    }
    files.update(runtime_source_files())
    return files


def write_zip(destination: Path, root_name: str, files: dict[Path, bytes]) -> None:
    with zipfile.ZipFile(destination, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for relative, content in sorted(files.items(), key=lambda item: item[0].as_posix()):
            info = zipfile.ZipInfo(f"{root_name}/{relative.as_posix()}", date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            archive.writestr(info, content)


def write_tar(destination: Path, root_name: str, files: dict[Path, bytes]) -> None:
    with destination.open("wb") as raw:
        with tarfile.open(fileobj=raw, mode="w:gz", format=tarfile.PAX_FORMAT) as archive:
            for relative, content in sorted(files.items(), key=lambda item: item[0].as_posix()):
                info = tarfile.TarInfo(f"{root_name}/{relative.as_posix()}")
                info.size = len(content)
                info.mode = 0o755 if relative == LINUX else 0o644
                info.uid = info.gid = 0
                info.uname = info.gname = "root"
                info.mtime = 0
                archive.addfile(info, io.BytesIO(content))


def main() -> None:
    parser = argparse.ArgumentParser(description="Build Windows/Linux ERP_MCP qualification packages")
    parser.add_argument("--output-dir", type=Path, default=OUT, help="Destination directory (default: dist/remote-qualification)")
    output_dir = parser.parse_args().output_dir.expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    artifacts = {
        "erp-mcp-qualification-windows-preflight.zip": lambda path: write_zip(
            path, "erp-mcp-qualification-windows", package_files(WINDOWS)
        ),
        "erp-mcp-qualification-linux-preflight.tar.gz": lambda path: write_tar(
            path, "erp-mcp-qualification-linux", package_files(LINUX)
        ),
    }
    collisions = [
        name for name in (*artifacts.keys(), "SHA256SUMS.txt")
        if (output_dir / name).exists()
    ]
    if collisions:
        raise SystemExit(
            "Refusing to overwrite existing qualification artifacts: " + ", ".join(collisions)
            + ". Choose a new --output-dir."
        )
    digests: list[str] = []
    for filename, build in artifacts.items():
        target = output_dir / filename
        build(target)
        digest = hashlib.sha256(target.read_bytes()).hexdigest()
        digests.append(f"{digest}  {filename}")
        print(f"Created {target} sha256={digest}")
    (output_dir / "SHA256SUMS.txt").write_text("\n".join(digests) + "\n", encoding="ascii")


if __name__ == "__main__":
    main()
