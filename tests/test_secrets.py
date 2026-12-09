import errno
import os

import pytest

from business_ai_gateway.secret_files import SecretDirectoryUnavailable, protect_secret_directory
from business_ai_gateway.secrets import FileSecrets


def _private_secret_root(tmp_path):
    root = tmp_path / "erp-mcp-rsv-secret-tests"
    root.mkdir()
    protect_secret_directory(root)
    return root


def _write_secret(path, value):
    path.write_text(value, encoding="utf-8")
    if os.name != "nt":
        path.chmod(0o600)


@pytest.mark.asyncio
async def test_file_secret_provider_blocks_path_escape(tmp_path):
    root = _private_secret_root(tmp_path)
    provider = FileSecrets(str(root))
    _write_secret(root / "user", "alice")
    assert await provider.get("user") == "alice"
    with pytest.raises(ValueError):
        await provider.get("../etc/passwd")


@pytest.mark.asyncio
async def test_file_secret_provider_observes_rotation_and_revocation_without_restart(tmp_path):
    root = _private_secret_root(tmp_path)
    provider = FileSecrets(str(root))
    secret_path = root / "onec-password"
    _write_secret(secret_path, "synthetic-old-value")

    assert await provider.get("onec-password") == "synthetic-old-value"

    replacement = root / "onec-password.next"
    _write_secret(replacement, "synthetic-new-value")
    replacement.replace(secret_path)
    assert await provider.get("onec-password") == "synthetic-new-value"

    secret_path.unlink()
    with pytest.raises(FileNotFoundError):
        await provider.get("onec-password")


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits are not authoritative on Windows")
async def test_file_secret_provider_rejects_group_or_world_readable_file(tmp_path):
    root = _private_secret_root(tmp_path)
    secret = root / "credential"
    _write_secret(secret, "synthetic-value")
    secret.chmod(0o644)

    with pytest.raises(SecretDirectoryUnavailable):
        await FileSecrets(str(root)).get("credential")


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits are not authoritative on Windows")
async def test_file_secret_provider_rejects_group_or_world_accessible_root(tmp_path):
    root = _private_secret_root(tmp_path)
    _write_secret(root / "credential", "synthetic-value")
    root.chmod(0o755)

    with pytest.raises(SecretDirectoryUnavailable):
        await FileSecrets(str(root)).get("credential")


@pytest.mark.asyncio
async def test_file_secret_provider_rejects_symlink(tmp_path):
    root = _private_secret_root(tmp_path)
    outside = tmp_path / "outside-secret"
    _write_secret(outside, "synthetic-value")
    alias = root / "credential"
    try:
        alias.symlink_to(outside)
    except OSError as exc:
        if os.name == "nt" and getattr(exc, "winerror", None) in {5, 1314}:
            pytest.skip("Windows symlink creation is unavailable to this test identity")
        raise

    with pytest.raises(SecretDirectoryUnavailable):
        await FileSecrets(str(root)).get("credential")


@pytest.mark.asyncio
async def test_file_secret_provider_rejects_hardlink(tmp_path):
    root = _private_secret_root(tmp_path)
    outside = tmp_path / "outside-secret"
    _write_secret(outside, "synthetic-value")
    alias = root / "credential"
    try:
        os.link(outside, alias)
    except OSError as exc:
        if getattr(exc, "winerror", None) in {1, 50} or getattr(exc, "errno", None) in {errno.ENOSYS, errno.EOPNOTSUPP}:
            pytest.skip("The current filesystem does not support hard links")
        raise

    with pytest.raises(SecretDirectoryUnavailable):
        await FileSecrets(str(root)).get("credential")


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "nt", reason="Windows drive/alternate-stream syntax only")
async def test_file_secret_provider_rejects_windows_colon_reference(tmp_path):
    root = _private_secret_root(tmp_path)

    with pytest.raises(ValueError):
        await FileSecrets(str(root)).get("credential:stream")


@pytest.mark.skipif(os.name != "nt", reason="Windows handle phases only")
def test_file_secret_provider_windows_handle_read_phase_diagnostic(tmp_path):
    import msvcrt

    from business_ai_gateway import secret_files

    root = _private_secret_root(tmp_path)
    (root / "credential").write_text("synthetic-handle-check", encoding="utf-8")
    root_handle = None
    file_handle = None
    descriptor = None
    kernel = None
    try:
        try:
            root_handle = secret_files._create_windows_root_handle(root)
        except Exception:
            pytest.fail("Windows phase failed: create root handle", pytrace=False)

        try:
            file_handle = secret_files._open_windows_secret_handle(root_handle, root, "credential")
        except Exception:
            pytest.fail("Windows phase failed: open secret handle", pytrace=False)

        try:
            secret_files._verify_windows_handle(file_handle, directory=False)
        except secret_files.SecretDirectoryUnavailable as exc:
            pytest.fail(
                f"Windows phase failed: verify secret handle; reason_code={exc.reason_code}",
                pytrace=False,
            )
        except Exception:
            pytest.fail("Windows phase failed: verify secret handle", pytrace=False)

        try:
            descriptor = msvcrt.open_osfhandle(file_handle, os.O_RDONLY | os.O_BINARY)
            file_handle = None
            with os.fdopen(descriptor, "r", encoding="utf-8") as secret_file:
                descriptor = None
                value = secret_file.read().strip()
        except Exception:
            pytest.fail("Windows phase failed: convert handle and read content", pytrace=False)

        assert value == "synthetic-handle-check", "Windows diagnostic read mismatched synthetic content"
    finally:
        _, kernel = secret_files._windows_libraries()
        if descriptor is not None:
            os.close(descriptor)
        if file_handle is not None:
            kernel.CloseHandle(file_handle)
        if root_handle is not None:
            kernel.CloseHandle(root_handle)
