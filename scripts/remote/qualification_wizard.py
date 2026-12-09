#!/usr/bin/env python3
"""Interactive setup for an isolated ERP_MCP qualification host.

This wizard installs private PostgreSQL and Redis dependencies, builds the
manifest-bound gateway image, and can start the gateway after explicit
configuration checks. Admin UI is served by the gateway; IdP and 1C/OpenAI
connectivity remain external qualification steps.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Callable, Iterator
from urllib.parse import urlsplit


SCHEMA_VERSION = 1
DEFAULT_STATE = Path.home() / ".erp_mcp" / "qualification"
DEPENDENCY_COMPOSE = Path(__file__).resolve().parent / "qualification-wizard" / "compose.dependencies.yml"
GATEWAY_COMPOSE = Path(__file__).resolve().parent / "qualification-wizard" / "compose.gateway.yml"
PACKAGE_ROOT = Path(__file__).resolve().parents[2]
RUNTIME_ROOT = PACKAGE_ROOT / "runtime"
SOURCE_MANIFEST = RUNTIME_ROOT / "SOURCE_MANIFEST.sha256"
_SOURCE_MANIFEST_DIGEST: str | None = None
# The Docker daemon the operator approved: set once by bind_docker_target(); every later Docker/Compose
# call is pinned to its endpoint and re-checks its daemon ID before running.
_BOUND_DOCKER_TARGET: dict[str, str] | None = None
MAX_SOURCE_FILE_BYTES = 64 * 1024 * 1024
MAX_SOURCE_BUNDLE_BYTES = 512 * 1024 * 1024
DEPENDENCY_SECRETS = ("postgres_owner_password", "redis_password")
DATABASE_ROLE_SECRETS = {
    "business_ai_app": "database_app_password",
    "business_ai_admin": "database_admin_password",
    "business_ai_control_api": "database_control_api_password",
    "business_ai_capability_writer_login": "database_capability_writer_password",
    "business_ai_capability_acceptor_login": "database_capability_acceptor_password",
}
GATEWAY_ENV_ALLOWLIST = (
    "BAG_PUBLIC_MCP_URL", "BAG_OAUTH_ENABLED", "BAG_OAUTH_ISSUER", "BAG_OAUTH_AUDIENCE",
    "BAG_OAUTH_ADDITIONAL_AUDIENCES", "BAG_OAUTH_REQUIRED_SCOPE", "BAG_OAUTH_JWKS_URL",
    "BAG_OAUTH_ALGORITHMS", "BAG_DATABASE_URL", "BAG_ADMIN_DATABASE_URL",
    "BAG_ADMIN_CONTROL_DATABASE_URL",
    "BAG_CHANGE_LEDGER_DATABASE_URL", "BAG_REDIS_URL", "BAG_SOURCE_HOST_ALLOWLIST",
    "BAG_SOURCE_EGRESS_CIDRS", "BAG_SIDECAR_EGRESS_CIDRS", "BAG_ODATA_SIDECAR_URL",
    "BAG_ODATA_SIDECAR_TOKEN", "BAG_SECRET_PROVIDER", "BAG_SECRET_FILE_ROOT",
    "BAG_GCP_PROJECT_ID", "BAG_ADMIN_API_ENABLED", "BAG_ADMIN_MUTATIONS_ENABLED",
    "BAG_ADMIN_UI_ENABLED", "BAG_ADMIN_OAUTH_AUDIENCE", "BAG_ADMIN_OAUTH_REQUIRED_SCOPE",
    "BAG_ADMIN_OIDC_AUTHORIZATION_URL", "BAG_ADMIN_OIDC_TOKEN_URL", "BAG_ADMIN_OIDC_CLIENT_ID",
    "BAG_ADMIN_OIDC_CLIENT_SECRET", "BAG_ADMIN_OIDC_REDIRECT_URI",
    "BAG_ADMIN_SOURCE_ALLOWED_HOSTS", "BAG_ADMIN_SOURCE_ALLOWED_CIDRS",
    "BAG_CAPABILITY_OBSERVATION_DATABASE_URL", "BAG_CAPABILITY_ACCEPTANCE_DATABASE_URL",
)
DOCKER_CLIENT_ENV_ALLOWLIST = (
    "PATH", "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH",
    "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "PROGRAMFILES",
    "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG", "DOCKER_CERT_PATH",
    "DOCKER_TLS_VERIFY", "DOCKER_API_VERSION",
)
REPORT_STAGES = (
    ("preflight", "Проверка сервера"),
    ("dependencies", "PostgreSQL и Redis"),
    ("gateway_image", "Образ gateway ERP_MCP"),
    ("database_schema", "Роли и схема PostgreSQL"),
    ("gateway_config", "Конфигурация gateway"),
    ("gateway", "Шлюз ERP_MCP"),
    ("tunnel_client_install", "OpenAI tunnel-client (локальная установка)"),
    ("one_c", "Подключение к тестовой 1С"),
    ("identity", "Вход и проверка прав"),
    ("tunnel", "Secure MCP Tunnel"),
    ("chatgpt", "Приложение ChatGPT и OAuth"),
    ("accountant", "Права тестового бухгалтера"),
    ("admin", "Админка и отдельная учётная запись администратора"),
)
SAFE_STAGE_STATES = {
    "NOT_STARTED", "NOT_RUN", "IN_PROGRESS", "READY", "FAILED", "STOPPED", "BLOCKED",
    "EXTERNAL_REQUIRED", "IMAGE_READY", "CONNECTED", "AUTHENTICATED", "AUTHORIZED", "QUALIFIED",
    "CONFIG_VALIDATED", "INSTALLED", "USER_REPORTED",
}
MANUAL_HANDOFF_STAGES = (
    ("gateway_config", "Защищённая передача production-конфигурации gateway"),
    ("identity", "Вход и проверка прав в IdP"),
    ("tunnel_client_install", "Установка tunnel-client на выбранном отдельном узле"),
    ("tunnel", "Создание Secure MCP Tunnel и запуск tunnel-client"),
    ("chatgpt", "Добавление приложения MCP в ChatGPT и вход по OAuth"),
    ("accountant", "Проверка ограниченных прав тестового бухгалтера"),
    ("admin", "Вход в Admin Control Center под отдельной учётной записью"),
)
MANUAL_HANDOFF_GUIDANCE = {
    "gateway_config": (
        "Перед запуском шлюза передайте production-настройки через защищённую среду развёртывания.",
        "HTTPS/OAuth: BAG_PUBLIC_MCP_URL, BAG_OAUTH_ENABLED=true, BAG_OAUTH_ISSUER, BAG_OAUTH_AUDIENCE (равен public URL), BAG_OAUTH_JWKS_URL, BAG_OAUTH_REQUIRED_SCOPE=onec:read.",
        "Сеть источника: BAG_SOURCE_HOST_ALLOWLIST без wildcard и BAG_SOURCE_EGRESS_CIDRS; для согласованного sidecar также BAG_ODATA_SIDECAR_URL и BAG_SIDECAR_EGRESS_CIDRS.",
        "Базы: отдельные runtime/admin роли и BAG_DATABASE_URL, BAG_ADMIN_DATABASE_URL, BAG_REDIS_URL; владельческий DSN миграций gateway не получает. В production не используйте BAG_SECRET_PROVIDER=env.",
        "Admin UI: BAG_ADMIN_API_ENABLED, BAG_ADMIN_UI_ENABLED, отдельные BAG_ADMIN_OAUTH_AUDIENCE / BAG_ADMIN_OAUTH_REQUIRED_SCOPE и BAG_ADMIN_OIDC_*; mutations требуют BAG_ADMIN_CONTROL_DATABASE_URL.",
        "DSN и OIDC client secret передавайте только в защищённой среде развёртывания. Не вводите их сюда.",
        "Проверка Settings подтвердит только форму конфигурации, не учётные данные, доступность сервера или права.",
    ),
    "identity": (
        "Зарегистрируйте ERP_MCP как отдельный клиент в корпоративном OIDC/IdP.",
        "Создайте две разные тестовые личности: бухгалтеру выдайте только разрешённые source/company grants и scope onec:read; администратору — отдельную роль erp_mcp:admin.",
        "Проверьте успешный вход каждой личности и отказ бухгалтера вне разрешённой организации. Не используйте роль администратора как доказательство прав бухгалтера.",
    ),
    "tunnel_client_install": (
        "На Windows запустите `py -3 install_tunnel_client.py`; на Linux — `python3 install_tunnel_client.py`.",
        "Если клиент уже имеет состояние INSTALLED, этот шаг пропускается. Установка сама не создаёт tunnel или runtime key.",
    ),
    "tunnel": (
        "В OpenAI Platform откройте https://platform.openai.com/settings/organization/tunnels, создайте/выберите Secure MCP Tunnel и свяжите его с целевыми Platform organization и ChatGPT workspace.",
        "Создателю нужны Tunnels Read + Manage; runtime key клиента — только Tunnels Read + Use. Создайте ключ в Platform, но не вставляйте его в этот мастер.",
        "После запуска и проверки gateway запустите `start_tunnel_client.py`: он отдельно спросит tunnel_id, MCP endpoint и runtime key скрытым вводом, выполнит doctor и спросит подтверждение запуска.",
        "Для клиента на том же сервере используется http://127.0.0.1:8765/mcp; для другого узла — только HTTPS. Не вводите адрес 1С как MCP endpoint.",
    ),
    "chatgpt": (
        "В ChatGPT web откройте Plugins → + → Add custom MCP server → Connection: Tunnel.",
        "Выберите созданный tunnel или вставьте tunnel_id; частный MCP URL вводится только на tunnel-host, не в ChatGPT. Пройдите OAuth под отдельной тестовой личностью бухгалтера.",
        "Приложение создаётся в интерфейсе ChatGPT вручную; этот мастер не создаёт и не авторизует его.",
    ),
    "accountant": (
        "Войдите в ChatGPT и ERP_MCP под тестовым аккаунтом бухгалтера.",
        "Проверьте доступ только к разрешённым источнику и организации, затем запрос вне гранта должен быть отклонён. Публичная поверхность ERP_MCP остаётся только для чтения.",
    ),
    "admin": (
        "Откройте отдельный HTTPS адрес Admin Control Center, а не MCP endpoint.",
        "Настройте отдельную Admin OIDC личность и scope erp_mcp:admin; войдите и проверьте роль, управление грантами и журнал действий. Не используйте бухгалтерскую учётную запись.",
    ),
}


class WizardError(RuntimeError):
    pass


@contextmanager
def exclusive_lock(path: Path) -> Iterator[None]:
    """Hold a kernel lock for the process lifetime; never auto-break stale locks."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+b")
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            if handle.read(1) == b"":
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise WizardError("Другой экземпляр мастера уже использует этот каталог состояния.") from exc
        else:
            import fcntl

            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise WizardError("Другой экземпляр мастера уже использует этот каталог состояния.") from exc
        yield
    finally:
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        handle.close()


def secure_directory(path: Path) -> Path:
    path = path.expanduser().resolve()
    project_root = Path(__file__).resolve().parents[2]
    try:
        path.relative_to(project_root)
    except ValueError:
        pass
    else:
        raise WizardError("Каталог состояния должен находиться вне папки проекта.")
    path.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        path.chmod(0o700)
        return path
    # Restrict the state directory to the current Windows account and SYSTEM.
    subprocess.run(
        ["icacls", str(path), "/inheritance:r", "/grant:r", f"{os.environ.get('USERNAME', '')}:(OI)(CI)F", "SYSTEM:(OI)(CI)F"],
        check=True,
        capture_output=True,
        text=True,
    )
    return path


def write_journal(path: Path, journal: dict) -> None:
    """Atomically persist only non-secret wizard progress."""
    fd, temporary = tempfile.mkstemp(prefix=".wizard-", suffix=".tmp", dir=path.parent)
    try:
        if os.name != "nt":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(journal, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def write_status_report(path: Path, journal: dict) -> None:
    """Write a value-free operator summary derived from the private journal."""
    stages = journal.get("stages", {})
    overall = journal.get("overall_status", "IN_PROGRESS")
    if not isinstance(overall, str) or not re.fullmatch(r"[A-Z_]{1,48}", overall):
        overall = "UNKNOWN"
    hostname = platform.node()
    if not isinstance(hostname, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,253}", hostname):
        hostname = "unknown"
    timestamp = journal.get("updated_at")
    try:
        parsed_timestamp = datetime.fromisoformat(timestamp)
        if parsed_timestamp.tzinfo is None:
            raise ValueError("timestamp must include a timezone")
        timestamp = parsed_timestamp.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError):
        timestamp = "unknown"
    lines = [
        "# ERP_MCP qualification status",
        "",
        f"- Host: `{hostname}`",
        f"- Updated (UTC): `{timestamp}`",
        f"- Overall state: `{overall}`",
    ]
    deployment = journal.get("deployment", {})
    package_digest = deployment.get("package_payload_sha256") if isinstance(deployment, dict) else None
    if isinstance(package_digest, str) and re.fullmatch(r"[a-f0-9]{64}", package_digest):
        lines.append(f"- Installer payload SHA-256: `{package_digest}`")
    lines.extend([
        "",
        "| Stage | State |",
        "|---|---|",
    ])
    for key, label in REPORT_STAGES:
        state = stages.get(key, "NOT_RUN") if isinstance(stages, dict) else "NOT_RUN"
        if not isinstance(state, str) or state not in SAFE_STAGE_STATES:
            state = "UNKNOWN"
        lines.append(f"| {label} | `{state}` |")
    lines.extend([
        "",
        "This report contains status only. It does not contain database passwords, DSNs, tunnel keys,",
        "identity tokens, 1C credentials, or accounting data.",
        "",
        "A ready PostgreSQL/Redis stage does not mean ERP_MCP, 1C, identity, accountant permissions,",
        "the ChatGPT app, or Admin Control Center has been configured.",
        "",
    ])
    content = "\n".join(lines)
    fd, temporary = tempfile.mkstemp(prefix=".qualification-status-", suffix=".tmp", dir=path.parent)
    try:
        if os.name != "nt":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def create_private_secrets(directory: Path) -> None:
    """Create a complete, immutable secret set atomically; never rotate on resume."""
    if is_link_or_junction(directory):
        raise WizardError("Каталог секретов инфраструктуры является ссылкой; установка остановлена.")
    if directory.exists():
        if not directory.is_dir():
            raise WizardError("Каталог секретов инфраструктуры недоступен; установка остановлена.")
        for name in DEPENDENCY_SECRETS:
            read_private_secret(
                directory, name, r"[A-Za-z0-9_-]{40,100}",
                "Секрет инфраструктуры отсутствует, повреждён или является ссылкой; автоматическая ротация запрещена.",
            )
        return
    temporary = directory.with_name(f".{directory.name}.{uuid.uuid4().hex}.tmp")
    temporary.mkdir(mode=0o700)
    try:
        if os.name == "nt":
            subprocess.run(
                ["icacls", str(temporary), "/inheritance:r", "/grant:r",
                 f"{os.environ.get('USERNAME', '')}:(OI)(CI)F", "SYSTEM:(OI)(CI)F"],
                check=True, capture_output=True, text=True,
            )
        for name in DEPENDENCY_SECRETS:
            file_path = temporary / name
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            # Docker's local file-backed secret mounts may be read by a non-root
            # container UID; the parent remains owner-only (POSIX 0700 / Windows ACL).
            fd = os.open(file_path, flags, 0o644)
            with os.fdopen(fd, "w", encoding="ascii", newline="\n") as stream:
                stream.write(secrets.token_urlsafe(48) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
        os.rename(temporary, directory)
    except BaseException:
        shutil.rmtree(temporary, ignore_errors=True)
        raise


def read_private_secret(directory: Path, filename: str, pattern: str, error: str) -> str:
    """Read a regular secret file without following a final-component symlink."""
    if is_link_or_junction(directory):
        raise WizardError(error)
    path = directory / filename
    if is_link_or_junction(path):
        raise WizardError(error)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        with os.fdopen(os.open(path, flags), "r", encoding="ascii") as stream:
            if is_link_or_junction(path) or not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise WizardError(error)
            value = stream.read().strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise WizardError(error) from exc
    if not re.fullmatch(pattern, value):
        raise WizardError(error)
    return value


def is_link_or_junction(path: Path) -> bool:
    if path.is_symlink():
        return True
    is_junction = getattr(path, "is_junction", None)
    return bool(is_junction and is_junction())


def ensure_database_role_secrets(directory: Path) -> None:
    """Create missing isolated database-role passwords without rotating existing ones."""
    if is_link_or_junction(directory) or not directory.is_dir():
        raise WizardError("Каталог секретов недоступен; роли PostgreSQL не создавались.")
    for name in DATABASE_ROLE_SECRETS.values():
        path = directory / name
        try:
            read_private_secret(
                directory, name, r"[a-f0-9]{64}",
                "Секрет роли отсутствует, повреждён или является ссылкой; автоматическая ротация запрещена.",
            )
        except WizardError as exc:
            if path.exists() or is_link_or_junction(path):
                raise WizardError("Секрет роли повреждён; автоматическая ротация запрещена.") from exc
        else:
            continue
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        try:
            fd = os.open(path, flags, 0o600)
        except FileExistsError:
            read_private_secret(
                directory, name, r"[a-f0-9]{64}",
                "Секрет роли появился с неизвестным форматом; автоматическая ротация запрещена.",
            )
            continue
        with os.fdopen(fd, "w", encoding="ascii", newline="\n") as stream:
            stream.write(secrets.token_hex(32) + "\n")
            stream.flush()
            os.fsync(stream.fileno())


def qualification_database_environment(project_name: str, secret_dir: Path) -> dict[str, str]:
    if not re.fullmatch(r"erpmcpq-[0-9a-f]{12}", project_name):
        raise WizardError("Имя изолированной базы недопустимо; настройки gateway не переданы.")
    passwords: dict[str, str] = {}
    for role, filename in DATABASE_ROLE_SECRETS.items():
        passwords[role] = read_private_secret(
            secret_dir, filename, r"[a-f0-9]{64}",
            "Секрет роли отсутствует, повреждён или является ссылкой; настройки gateway не переданы.",
        )
    redis_password = read_private_secret(
        secret_dir, "redis_password", r"[A-Za-z0-9_-]{40,100}",
        "Секрет Redis отсутствует, повреждён или является ссылкой.",
    )
    return {
        "BAG_DATABASE_URL": f"postgresql://business_ai_app:{passwords['business_ai_app']}@postgres:5432/business_ai",
        "BAG_ADMIN_DATABASE_URL": f"postgresql://business_ai_admin:{passwords['business_ai_admin']}@postgres:5432/business_ai",
        "BAG_ADMIN_CONTROL_DATABASE_URL": f"postgresql://business_ai_control_api:{passwords['business_ai_control_api']}@postgres:5432/business_ai",
        "BAG_CAPABILITY_OBSERVATION_DATABASE_URL": (
            "postgresql://business_ai_capability_writer_login:"
            f"{passwords['business_ai_capability_writer_login']}@postgres:5432/business_ai"
        ),
        "BAG_CAPABILITY_ACCEPTANCE_DATABASE_URL": (
            "postgresql://business_ai_capability_acceptor_login:"
            f"{passwords['business_ai_capability_acceptor_login']}@postgres:5432/business_ai"
        ),
        "BAG_REDIS_URL": f"redis://:{redis_password}@redis:6379/0",
        "BAG_SECRET_PROVIDER": os.environ.get("BAG_SECRET_PROVIDER") or "file",
        "BAG_SECRET_FILE_ROOT": "/run/secrets",
    }


def migration_database_environment(project_name: str, secret_dir: Path) -> dict[str, str]:
    """The database-owner credential: only the dedicated migration container ever receives it."""
    if not re.fullmatch(r"erpmcpq-[0-9a-f]{12}", project_name):
        raise WizardError("Имя изолированной базы недопустимо; миграция не запускалась.")
    owner_password = read_private_secret(
        secret_dir, "postgres_owner_password", r"[A-Za-z0-9_-]{40,100}",
        "Секрет PostgreSQL отсутствует, повреждён или является ссылкой.",
    )
    return {
        "BAG_MIGRATION_DATABASE_URL": f"postgresql://business_ai_owner:{owner_password}@postgres:5432/business_ai",
    }


def docker_client_environment(*, include_gateway: bool = False) -> dict[str, str]:
    allowed = DOCKER_CLIENT_ENV_ALLOWLIST
    if include_gateway:
        allowed += GATEWAY_ENV_ALLOWLIST + ("ERP_MCP_QUALIFICATION_GATEWAY_PORT",)
    environment = {name: os.environ[name] for name in allowed if name in os.environ}
    if _BOUND_DOCKER_TARGET is not None:
        # An explicit DOCKER_HOST wins over any context, so the approved endpoint cannot be redirected.
        environment["DOCKER_HOST"] = _BOUND_DOCKER_TARGET["endpoint"]
        environment.pop("DOCKER_CONTEXT", None)
    return environment


def assert_bound_docker_daemon() -> None:
    """Re-check the approved daemon ID immediately before any privileged Docker/Compose side effect."""
    if _BOUND_DOCKER_TARGET is None:
        return
    try:
        completed = subprocess.run(
            ["docker", "info", "--format", "{{.ID}}"], capture_output=True, text=True,
            timeout=20, env=docker_client_environment(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise WizardError("Не удалось подтвердить Docker-демон перед операцией; операция остановлена.") from exc
    if completed.returncode or completed.stdout.strip() != _BOUND_DOCKER_TARGET["daemon_id"]:
        raise WizardError("Docker-демон отличается от подтверждённого оператором; операция остановлена.")


def compose_environment(
    project_name: str, secret_dir: Path, *, gateway_env_names: tuple[str, ...] = (),
) -> dict[str, str]:
    environment = docker_client_environment()
    for name in gateway_env_names:
        if name in os.environ:
            environment[name] = os.environ[name]
    environment["COMPOSE_PROJECT_NAME"] = project_name
    environment["ERP_MCP_QUALIFICATION_SECRET_DIR"] = str(secret_dir.resolve())
    environment["ERP_MCP_QUALIFICATION_SOURCE_SECRET_DIR"] = str((secret_dir / "source").resolve())
    environment["ERP_MCP_QUALIFICATION_RUNTIME_ROOT"] = str(RUNTIME_ROOT.resolve())
    environment["ERP_MCP_QUALIFICATION_SOURCE_MANIFEST_SHA256"] = source_manifest_digest()
    if "ERP_MCP_QUALIFICATION_GATEWAY_PORT" in os.environ:
        environment["ERP_MCP_QUALIFICATION_GATEWAY_PORT"] = os.environ["ERP_MCP_QUALIFICATION_GATEWAY_PORT"]
    if gateway_env_names:
        database_environment = qualification_database_environment(project_name, secret_dir)
        for name in gateway_env_names:
            if name in database_environment:
                environment[name] = database_environment[name]
    return environment


def package_payload_digest() -> str:
    """Fingerprint the executable package inputs used to create/resume this stack."""
    package_root = PACKAGE_ROOT
    launcher = Path("scripts/remote/qualification-wizard/windows/install.ps1" if os.name == "nt"
                    else "scripts/remote/qualification-wizard/linux/install.sh")
    payload_paths = (
        Path("scripts/remote/qualification_wizard.py"),
        Path("scripts/remote/qualification-wizard/compose.dependencies.yml"),
        Path("scripts/remote/qualification-wizard/compose.gateway.yml"),
        Path("runtime/SOURCE_MANIFEST.sha256"),
        Path("install_tunnel_client.py"),
        Path("start_tunnel_client.py"),
        launcher,
    )
    entries: dict[str, str] = {}
    for relative in payload_paths:
        candidate = package_root / relative
        try:
            content = candidate.read_bytes()
        except OSError as exc:
            raise WizardError("Установочный комплект неполный; продолжение инфраструктуры остановлено.") from exc
        entries[relative.as_posix()] = hashlib.sha256(content).hexdigest()
    canonical = json.dumps(entries, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _reset_source_manifest_cache() -> None:
    global _SOURCE_MANIFEST_DIGEST
    _SOURCE_MANIFEST_DIGEST = None


def _is_junction(path: Path) -> bool:
    checker = getattr(os.path, "isjunction", None)
    return bool(checker and checker(path))


def source_manifest_digest() -> str:
    if _SOURCE_MANIFEST_DIGEST is None:
        return verify_runtime_source_bundle()
    return _SOURCE_MANIFEST_DIGEST


def verify_runtime_source_bundle() -> str:
    """Verify every tracked Docker build input before any gateway image build."""
    global _SOURCE_MANIFEST_DIGEST
    if RUNTIME_ROOT.is_symlink() or _is_junction(RUNTIME_ROOT):
        raise WizardError("Каталог исходников gateway является ссылкой; комплект отклонён.")
    root = RUNTIME_ROOT.resolve()
    try:
        raw_manifest = SOURCE_MANIFEST.read_bytes()
        manifest = raw_manifest.decode("ascii")
    except (OSError, UnicodeDecodeError) as exc:
        raise WizardError("В комплекте отсутствует корректный манифест исходников gateway.") from exc
    if len(raw_manifest) > 2_000_000:
        raise WizardError("Манифест исходников gateway превышает допустимый размер.")
    seen: set[str] = set()
    total_bytes = 0
    required = {"Dockerfile", "requirements-runtime.lock", "LICENSE", "vendor/UPSTREAMS.md"}
    for line in manifest.splitlines():
        match = re.fullmatch(r"([a-f0-9]{64})  (.+)", line)
        if not match or len(seen) >= 5000:
            raise WizardError("Манифест исходников gateway имеет недопустимую структуру.")
        expected_digest, name = match.groups()
        relative = PurePosixPath(name)
        if (name in seen or name != relative.as_posix() or relative.is_absolute()
                or not relative.parts or any(part in {".", ".."} for part in relative.parts)
                or "\\" in name):
            raise WizardError("Манифест исходников gateway содержит повторный или небезопасный путь.")
        seen.add(name)
        candidate = RUNTIME_ROOT.joinpath(*relative.parts)
        cursor = RUNTIME_ROOT
        for part in relative.parts:
            cursor = cursor / part
            if cursor.is_symlink():
                raise WizardError("Манифест исходников gateway содержит символическую ссылку.")
        try:
            resolved = candidate.resolve(strict=True)
            if not resolved.is_relative_to(root) or not resolved.is_file():
                raise WizardError("Манифест исходников gateway выходит за границу каталога.")
            size = resolved.stat().st_size
            total_bytes += size
            if size > MAX_SOURCE_FILE_BYTES or total_bytes > MAX_SOURCE_BUNDLE_BYTES:
                raise WizardError("Исходный пакет gateway превышает ограничения размера.")
            actual_digest = hashlib.sha256(resolved.read_bytes()).hexdigest()
        except OSError as exc:
            raise WizardError("В комплекте отсутствует файл из манифеста gateway.") from exc
        if actual_digest != expected_digest:
            raise WizardError("Хэш исходника gateway не совпадает с манифестом; сборка отклонена.")
    if not required.issubset(seen):
        raise WizardError("Манифест gateway не включает обязательные build inputs.")
    # The manifest must describe the WHOLE Docker build context: any extra file, link or junction
    # (for example an unlisted module or SQL migration copied by a recursive COPY) is refused.
    actual: set[str] = set()
    def _walk_error(error: OSError) -> None:
        raise WizardError("Каталог исходников gateway не удалось полностью обойти; комплект отклонён.") from error

    for current, directories, files in os.walk(RUNTIME_ROOT, followlinks=False, onerror=_walk_error):
        current_path = Path(current)
        for name in (*directories, *files):
            entry = current_path / name
            if entry.is_symlink() or (os.name == "nt" and entry.is_dir() and _is_junction(entry)):
                raise WizardError("Каталог исходников gateway содержит ссылку или junction; комплект отклонён.")
        for name in files:
            actual.add((current_path / name).relative_to(RUNTIME_ROOT).as_posix())
    if actual - seen - {SOURCE_MANIFEST.name} or (seen - actual):
        raise WizardError("Контекст сборки gateway не совпадает с манифестом (лишние или отсутствующие файлы).")
    _SOURCE_MANIFEST_DIGEST = hashlib.sha256(raw_manifest).hexdigest()
    return _SOURCE_MANIFEST_DIGEST


def run_compose(project_name: str, secret_dir: Path, *arguments: str) -> str:
    return run_compose_files(project_name, secret_dir, (DEPENDENCY_COMPOSE,), *arguments)


def run_compose_files(
    project_name: str, secret_dir: Path, files: tuple[Path, ...], *arguments: str,
    allow_sudo: bool = True, input_text: str | None = None,
    gateway_env_names: tuple[str, ...] = (),
) -> str:
    command = ["docker", "compose", "--project-name", project_name]
    for compose_file in files:
        command.extend(("--file", str(compose_file)))
    command.extend(arguments)
    assert_bound_docker_daemon()
    environment = compose_environment(project_name, secret_dir, gateway_env_names=gateway_env_names)
    result = subprocess.run(
        command, cwd=DEPENDENCY_COMPOSE.parent, env=environment,
        capture_output=True, text=True, timeout=600, input=input_text,
    )
    if (allow_sudo and _BOUND_DOCKER_TARGET is None and result.returncode
            and os.name != "nt" and shutil.which("sudo")):
        diagnostic = f"{result.stdout or ''}\n{result.stderr or ''}".lower()
        if "permission denied" in diagnostic or "permissionerror" in diagnostic:
            subprocess.run(["sudo", "-v"], timeout=60, check=True, env=environment)
            result = subprocess.run(
                ["sudo", *command], cwd=DEPENDENCY_COMPOSE.parent,
                env=environment,
                capture_output=True, text=True, timeout=600, input=input_text,
            )
    if result.returncode:
        # Docker diagnostics can include paths, but never print their arbitrary raw output.
        raise WizardError(f"Compose не выполнил этап инфраструктуры (команда: {arguments[0]}, код {result.returncode}).")
    return result.stdout.strip()


def assert_gateway_image(project_name: str, image_id: str, source_digest: str) -> None:
    """Refuse to run anything unless the tag still points at the journal-bound, manifest-labelled image."""
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", image_id):
        raise WizardError("ID gateway image недопустим; операция не запускалась.")
    tag = f"{project_name}-gateway:qualification"
    label_format = "{{index .Config.Labels \"com.erp-mcp.qualification.source-sha256\"}}"
    tag_id = run_docker(["image", "inspect", "--format", "{{.Id}}", tag], timeout=30).strip()
    label = run_docker(["image", "inspect", "--format", label_format, image_id], timeout=30).strip()
    if tag_id != image_id or label != source_digest:
        raise WizardError("Gateway image изменился после проверки; операция остановлена.")


def build_gateway_image(journal: dict, save: Callable[[], None], secret_dir: Path) -> None:
    deployment = journal.setdefault("deployment", {})
    if not isinstance(deployment, dict):
        raise WizardError("Запись установки повреждена; сохранённый прогресс не изменён.")
    project_name = deployment.get("project_name")
    if not isinstance(project_name, str) or not re.fullmatch(r"erpmcpq-[0-9a-f]{12}", project_name):
        raise WizardError("Имя проекта в журнале недопустимо; образ gateway не собирался.")
    _reset_source_manifest_cache()
    source_digest = source_manifest_digest()
    if deployment.get("gateway_source_sha256") not in (None, source_digest):
        raise WizardError("Исходники gateway отличаются от сохранённой установки; сборка остановлена.")
    if deployment.get("gateway_image_state") == "READY":
        image_id = run_docker(
            ["image", "inspect", "--format", "{{.Id}}", f"{project_name}-gateway:qualification"],
            timeout=30,
        ).strip()
        label = run_docker(
            ["image", "inspect", "--format",
             "{{index .Config.Labels \"com.erp-mcp.qualification.source-sha256\"}}",
             f"{project_name}-gateway:qualification"], timeout=30,
        ).strip()
        if image_id != deployment.get("gateway_image_id") or label != source_digest:
            raise WizardError("Сохранённый gateway image не совпадает с журналом; автоматическая замена запрещена.")
        return

    deployment["gateway_source_sha256"] = source_digest
    deployment["gateway_image_state"] = "INTENT"
    save()
    image = f"{project_name}-gateway:qualification"
    existing_ids = run_docker(["image", "ls", "--quiet", image], timeout=30).splitlines()
    if existing_ids:
        image_id = run_docker(["image", "inspect", "--format", "{{.Id}}", image], timeout=30).strip()
        label = run_docker(
            ["image", "inspect", "--format",
             "{{index .Config.Labels \"com.erp-mcp.qualification.source-sha256\"}}", image], timeout=30,
        ).strip()
        if label != source_digest:
            raise WizardError("Тег gateway image уже принадлежит другому исходнику; существующий образ оставлен без изменений.")
        proof = deployment.get("gateway_build_proof")
        if proof != {"source_sha256": source_digest, "image_id": image_id}:
            deployment["gateway_image_state"] = "FAILED"
            save()
            raise WizardError(
                "Существующий gateway image не подтверждён проверенной сборкой (возможна отклонённая сборка); "
                "автоматическое принятие запрещено, нужна отдельно разрешённая чистая пересборка."
            )
    else:
        # A new build invalidates any earlier proof before a single build step runs.
        deployment.pop("gateway_build_proof", None)
        save()
        _reset_source_manifest_cache()
        if verify_runtime_source_bundle() != source_digest:
            raise WizardError("Исходники gateway изменились перед сборкой; сборка остановлена.")
        run_compose_files(
            project_name,
            secret_dir,
            (DEPENDENCY_COMPOSE, GATEWAY_COMPOSE),
            "--profile", "gateway", "build", "gateway",
        )
        _reset_source_manifest_cache()
        try:
            if verify_runtime_source_bundle() != source_digest:
                raise WizardError("Исходники gateway изменились во время сборки; образ не принят.")
        except WizardError:
            deployment["gateway_image_state"] = "FAILED"
            deployment.pop("gateway_build_proof", None)
            save()
            raise
        try:
            image_id = run_docker(["image", "inspect", "--format", "{{.Id}}", image], timeout=30).strip()
            label = run_docker(
                ["image", "inspect", "--format",
                 "{{index .Config.Labels \"com.erp-mcp.qualification.source-sha256\"}}", image], timeout=30,
            ).strip()
        except (WizardError, OSError, subprocess.SubprocessError):
            deployment["gateway_image_state"] = "FAILED"
            deployment.pop("gateway_build_proof", None)
            save()
            raise
        if re.fullmatch(r"sha256:[a-f0-9]{64}", image_id) and label == source_digest:
            # Proof binds the verified source digest AND the exact image ID produced by this build.
            deployment["gateway_build_proof"] = {"source_sha256": source_digest, "image_id": image_id}
            save()
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", image_id) or label != source_digest:
        deployment["gateway_image_state"] = "FAILED"
        deployment.pop("gateway_build_proof", None)
        save()
        raise WizardError("Собранный образ gateway не прошёл сверку идентификатора и исходников.")
    deployment["gateway_image_id"] = image_id
    deployment["gateway_image_state"] = "READY"
    save()


def validate_gateway_configuration(project_name: str, image_id: str, secret_dir: Path) -> None:
    """Run production Settings validation without starting the gateway or printing values."""
    required = (
        "BAG_PUBLIC_MCP_URL", "BAG_OAUTH_ENABLED", "BAG_OAUTH_ISSUER",
        "BAG_OAUTH_AUDIENCE", "BAG_OAUTH_JWKS_URL", "BAG_DATABASE_URL",
        "BAG_ADMIN_DATABASE_URL", "BAG_REDIS_URL",
        "BAG_SECRET_PROVIDER", "BAG_SOURCE_HOST_ALLOWLIST", "BAG_SOURCE_EGRESS_CIDRS",
        "BAG_ADMIN_API_ENABLED", "BAG_ADMIN_UI_ENABLED", "BAG_ADMIN_OAUTH_AUDIENCE",
        "BAG_ADMIN_OIDC_AUTHORIZATION_URL", "BAG_ADMIN_OIDC_TOKEN_URL",
        "BAG_ADMIN_OIDC_CLIENT_ID", "BAG_ADMIN_OIDC_REDIRECT_URI",
    )
    environment = docker_client_environment(include_gateway=True)
    environment.update(qualification_database_environment(project_name, secret_dir))
    missing = [name for name in required if not environment.get(name)]
    if missing:
        raise WizardError("Не заданы обязательные настройки gateway: " + ", ".join(missing))
    if environment["BAG_SECRET_PROVIDER"].lower() not in {"file", "gcp"}:
        raise WizardError("BAG_SECRET_PROVIDER должен быть file или gcp для production.")
    if any(environment[name].lower() != "true" for name in (
        "BAG_OAUTH_ENABLED", "BAG_ADMIN_API_ENABLED", "BAG_ADMIN_UI_ENABLED",
    )):
        raise WizardError("Для квалификации обязательны включённые MCP OAuth, Admin API и Admin UI.")
    if environment["BAG_ADMIN_OAUTH_AUDIENCE"] == environment["BAG_OAUTH_AUDIENCE"]:
        raise WizardError("BAG_ADMIN_OAUTH_AUDIENCE должен отличаться от MCP audience.")
    if environment.get("BAG_ADMIN_MUTATIONS_ENABLED", "false").lower() == "true":
        if not environment.get("BAG_ADMIN_CONTROL_DATABASE_URL"):
            raise WizardError("Для Admin mutations требуется BAG_ADMIN_CONTROL_DATABASE_URL.")
    if not re.fullmatch(r"erpmcpq-[0-9a-f]{12}", project_name):
        raise WizardError("Имя изолированной сети недопустимо; проверка не запускалась.")
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", image_id):
        raise WizardError("ID gateway image недопустим; проверка не запускалась.")
    arguments = [
        "run", "--rm", "--network", f"{project_name}_qualification_internal",
        "--read-only", "--tmpfs", "/tmp:size=16m,noexec,nosuid",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--env", "BAG_ENVIRONMENT=production",
    ]
    for name in GATEWAY_ENV_ALLOWLIST:
        arguments.extend(("--env", name))
    arguments.extend((
        "--entrypoint", "python", image_id, "-c",
        "from business_ai_gateway.settings import Settings; Settings()",
    ))
    run_docker(
        arguments, timeout=120, allow_sudo=False, include_gateway_env=True,
        environment_overrides=qualification_database_environment(project_name, secret_dir),
    )


def write_pinned_gateway_override(secret_dir: Path, image_id: str) -> Path:
    """Compose override that makes the gateway service use the exact verified image ID, never the tag."""
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", image_id):
        raise WizardError("ID gateway image недопустим; запуск остановлен.")
    path = secret_dir / "gateway.pinned.compose.yml"
    content = f"services:\n  gateway:\n    image: {image_id}\n    pull_policy: never\n"
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "w", encoding="ascii", newline="\n") as stream:
        stream.write(content)
    return path


def gateway_container_state(
    project_name: str, image_id: str, secret_dir: Path,
) -> tuple[str, bool] | None:
    """Return the exact gateway container ID and running flag for this Compose project."""
    output = run_compose_files(
        project_name, secret_dir, (DEPENDENCY_COMPOSE, GATEWAY_COMPOSE),
        "--profile", "gateway", "ps", "--all", "--quiet", "gateway",
        gateway_env_names=GATEWAY_ENV_ALLOWLIST,
    )
    container_ids = [item.strip() for item in output.splitlines() if item.strip()]
    if len(container_ids) > 1 or any(not re.fullmatch(r"[a-f0-9]{12,64}", item) for item in container_ids):
        raise WizardError("Состояние gateway неоднозначно; автоматическое продолжение остановлено.")
    if not container_ids:
        return None
    container_id = container_ids[0]
    actual_image_id = run_docker(
        ["inspect", "--format", "{{.Image}}", container_id], timeout=30,
    ).strip()
    running = run_docker(
        ["inspect", "--format", "{{.State.Running}}", container_id], timeout=30,
    ).strip()
    if actual_image_id != image_id or running not in {"true", "false"}:
        raise WizardError("Gateway container не совпадает с проверенным образом; он оставлен без изменений.")
    return container_id, running == "true"


def ensure_gateway_service(
    journal: dict, save: Callable[[], None], secret_dir: Path, status_path: Path, *, allow_start: bool,
) -> bool:
    """Reconcile or explicitly start only the journal-bound gateway container."""
    def persist() -> None:
        save()
        write_status_report(status_path, journal)

    stages = journal.get("stages")
    deployment = journal.get("deployment")
    if not isinstance(stages, dict) or not isinstance(deployment, dict):
        raise WizardError("Журнал установки повреждён; gateway не запускался.")
    project_name = deployment.get("project_name")
    image_id = deployment.get("gateway_image_id")
    source_digest = source_manifest_digest()
    if not isinstance(project_name, str) or not re.fullmatch(r"erpmcpq-[0-9a-f]{12}", project_name):
        raise WizardError("Имя изолированного проекта недопустимо; gateway не запускался.")
    if not isinstance(image_id, str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", image_id):
        raise WizardError("ID проверенного gateway image отсутствует; gateway не запускался.")
    if (
        stages.get("dependencies") != "READY"
        or stages.get("gateway_image") != "IMAGE_READY"
        or stages.get("database_schema") != "READY"
        or stages.get("gateway_config") != "CONFIG_VALIDATED"
        or deployment.get("gateway_source_sha256") != source_digest
    ):
        raise WizardError("Gateway требует готовые зависимости, роли/миграции и проверенную текущую конфигурацию.")
    port = os.environ.get("ERP_MCP_QUALIFICATION_GATEWAY_PORT", "8765")
    if not re.fullmatch(r"[0-9]{1,5}", port) or not 1024 <= int(port) <= 65535:
        raise WizardError("Порт gateway должен быть числом от 1024 до 65535; сервис не запускался.")

    image_tag = f"{project_name}-gateway:qualification"
    tagged_image_id = run_docker(["image", "inspect", "--format", "{{.Id}}", image_tag], timeout=30).strip()
    tagged_source_digest = run_docker(
        ["image", "inspect", "--format",
         "{{index .Config.Labels \"com.erp-mcp.qualification.source-sha256\"}}", image_tag],
        timeout=30,
    ).strip()
    if tagged_image_id != image_id or tagged_source_digest != source_digest:
        if stages.get("gateway") == "INSTALLED":
            stages["gateway"] = "FAILED"
            journal["overall_status"] = "GATEWAY_FAILED"
            save()
        raise WizardError("Gateway image tag не совпадает с образом и манифестом в журнале; запуск запрещён.")

    try:
        observed = gateway_container_state(project_name, image_id, secret_dir)
    except (WizardError, OSError, subprocess.SubprocessError):
        if stages.get("gateway") == "INSTALLED":
            stages["gateway"] = "FAILED"
            journal["overall_status"] = "GATEWAY_FAILED"
            save()
        raise
    operation_list = journal.setdefault("operations", {})
    if not isinstance(operation_list, dict):
        raise WizardError("Раздел операций журнала повреждён; gateway не запускался.")
    history = operation_list.setdefault("gateway_start", [])
    if not isinstance(history, list):
        raise WizardError("История запуска gateway повреждена; gateway не запускался.")

    if observed is not None and observed[1]:
        operation = next(
            (item for item in reversed(history)
             if isinstance(item, dict) and item.get("state") == "INTENT" and item.get("image_id") == image_id),
            None,
        )
        if operation is None:
            operation = {
                "operation_id": uuid.uuid4().hex,
                "image_id": image_id,
                "expected": "observe the exact gateway image running in the isolated Compose project",
            }
            history.append(operation)
            del history[:-20]
        operation["state"] = "OBSERVED"
        operation["outcome"] = "EXACT_IMAGE_CONTAINER_RUNNING"
        deployment["gateway_container_id"] = observed[0]
        stages["gateway"] = "INSTALLED"
        journal["overall_status"] = "GATEWAY_INSTALLED"
        persist()
        return True

    if observed is not None:
        deployment["gateway_container_id"] = observed[0]
        if stages.get("gateway") == "INSTALLED":
            stages["gateway"] = "FAILED"
            journal["overall_status"] = "GATEWAY_FAILED"
            persist()
            raise WizardError("Gateway was recorded as running but is now stopped; no automatic restart was attempted.")
        stages["gateway"] = "STOPPED"
        journal["overall_status"] = "GATEWAY_STOPPED"
        persist()
    elif stages.get("gateway") == "INSTALLED":
        stages["gateway"] = "FAILED"
        journal["overall_status"] = "GATEWAY_FAILED"
        persist()
        raise WizardError("Gateway was recorded as running but is now absent; no automatic restart was attempted.")
    elif deployment.get("gateway_container_id"):
        stages["gateway"] = "FAILED"
        journal["overall_status"] = "GATEWAY_FAILED"
        persist()
        raise WizardError("Previously observed gateway container is absent; replacement was refused.")
    elif stages.get("gateway") == "IN_PROGRESS":
        stages["gateway"] = "NOT_RUN"
        operation = next(
            (item for item in reversed(history)
             if isinstance(item, dict) and item.get("state") == "INTENT" and item.get("image_id") == image_id),
            None,
        )
        if operation is not None:
            operation["state"] = "OBSERVED"
            operation["outcome"] = "NO_CONTAINER_AFTER_INTENT"
        journal["overall_status"] = "DATABASE_SCHEMA_READY"
        persist()
    if not allow_start:
        return False

    # Recheck the exact current process environment immediately before the side effect.
    config_history = operation_list.setdefault("gateway_config", [])
    if not isinstance(config_history, list):
        raise WizardError("История проверки gateway-конфигурации повреждена; запуск не выполнялся.")
    config_operation = {
        "operation_id": uuid.uuid4().hex,
        "state": "INTENT",
        "image_id": image_id,
        "expected": "revalidate production Settings immediately before gateway start; no network requests",
    }
    config_history.append(config_operation)
    del config_history[:-20]
    stages["gateway_config"] = "IN_PROGRESS"
    persist()
    try:
        validate_gateway_configuration(project_name, image_id, secret_dir)
    except (WizardError, OSError, subprocess.SubprocessError):
        stages["gateway_config"] = "FAILED"
        config_operation["state"] = "OBSERVED"
        config_operation["outcome"] = "NOT_VALIDATED"
        persist()
        raise
    stages["gateway_config"] = "CONFIG_VALIDATED"
    config_operation["state"] = "OBSERVED"
    config_operation["outcome"] = "CONFIG_VALIDATED"
    persist()
    operation = {
        "operation_id": uuid.uuid4().hex,
        "state": "INTENT",
        "image_id": image_id,
        "expected": "start the exact manifest-bound gateway image on host loopback only",
    }
    history.append(operation)
    del history[:-20]
    stages["gateway"] = "IN_PROGRESS"
    persist()
    try:
        _reset_source_manifest_cache()
        assert_gateway_image(project_name, image_id, source_manifest_digest())
        pinned_override = write_pinned_gateway_override(secret_dir, image_id)
        run_compose_files(
            project_name, secret_dir, (DEPENDENCY_COMPOSE, GATEWAY_COMPOSE, pinned_override),
            "--profile", "gateway", "up", "--detach", "--no-build", "gateway",
            gateway_env_names=GATEWAY_ENV_ALLOWLIST,
        )
        observed = gateway_container_state(project_name, image_id, secret_dir)
    except (WizardError, OSError, subprocess.SubprocessError):
        try:  # best effort: never leave an unexpected gateway container running
            run_compose_files(
                project_name, secret_dir, (DEPENDENCY_COMPOSE, GATEWAY_COMPOSE),
                "--profile", "gateway", "stop", "gateway", gateway_env_names=GATEWAY_ENV_ALLOWLIST,
            )
        except (WizardError, OSError, subprocess.SubprocessError):
            pass
        stages["gateway"] = "FAILED"
        journal["overall_status"] = "GATEWAY_FAILED"
        operation["state"] = "OBSERVED"
        operation["outcome"] = "START_NOT_CONFIRMED"
        persist()
        raise
    if observed is None or not observed[1]:
        stages["gateway"] = "FAILED"
        journal["overall_status"] = "GATEWAY_FAILED"
        operation["state"] = "OBSERVED"
        operation["outcome"] = "CONTAINER_NOT_RUNNING"
        persist()
        raise WizardError("Gateway container не подтвердил состояние running; сырая диагностика скрыта.")
    operation["state"] = "OBSERVED"
    operation["outcome"] = "EXACT_IMAGE_CONTAINER_RUNNING"
    deployment["gateway_container_id"] = observed[0]
    stages["gateway"] = "INSTALLED"
    journal["overall_status"] = "GATEWAY_INSTALLED"
    persist()
    return True


def bootstrap_database_roles(project_name: str, secret_dir: Path) -> None:
    statements: list[str] = []
    for role, filename in DATABASE_ROLE_SECRETS.items():
        password = read_private_secret(
            secret_dir, filename, r"[a-f0-9]{64}",
            "Секрет роли отсутствует, повреждён или является ссылкой; SQL не запускался.",
        )
        statements.extend((
            "DO $rqw$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = "
            f"'{role}') THEN CREATE ROLE {role}; END IF; END $rqw$;",
            f"ALTER ROLE {role} LOGIN PASSWORD '{password}' NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;",
        ))
    for role in ("business_ai_capability_writer", "business_ai_capability_acceptor"):
        statements.extend((
            "DO $rqw$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = "
            f"'{role}') THEN CREATE ROLE {role}; END IF; END $rqw$;",
            f"ALTER ROLE {role} NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;",
        ))
    statements.extend((
        "GRANT business_ai_capability_writer TO business_ai_capability_writer_login;",
        "GRANT business_ai_capability_acceptor TO business_ai_capability_acceptor_login;",
    ))
    run_compose_files(
        project_name, secret_dir, (DEPENDENCY_COMPOSE,),
        "exec", "--no-TTY", "postgres", "psql", "-U", "business_ai_owner",
        "-d", "business_ai", "--set", "ON_ERROR_STOP=1",
        input_text="\n".join(statements) + "\n",
    )


def migrate_qualification_database(project_name: str, image_id: str, secret_dir: Path) -> None:
    """Run the tracked migrations from the exact verified image; only this container gets the owner DSN."""
    assert_gateway_image(project_name, image_id, source_manifest_digest())
    run_docker(
        [
            "run", "--rm", "--network", f"{project_name}_qualification_internal",
            "--read-only", "--tmpfs", "/tmp:size=16m,noexec,nosuid",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--env", "BAG_ENVIRONMENT=development", "--env", "BAG_MIGRATION_DATABASE_URL",
            "--entrypoint", "python", image_id, "scripts/migrate.py",
        ],
        timeout=600, allow_sudo=False,
        environment_overrides=migration_database_environment(project_name, secret_dir),
    )


def provision_private_dependencies(journal: dict, save: Callable[[], None], state_dir: Path) -> None:
    deployment = journal.setdefault("deployment", {})
    if not isinstance(deployment, dict):
        raise WizardError("Запись установки повреждена; сохранённый прогресс не изменён.")
    compose_digest = hashlib.sha256(DEPENDENCY_COMPOSE.read_bytes()).hexdigest()
    package_digest = package_payload_digest()
    if deployment.get("compose_sha256") not in (None, compose_digest):
        raise WizardError("Файл стека изменился после начала установки; автоматическое обновление остановлено.")
    prior_package_digest = deployment.get("package_payload_sha256")
    if prior_package_digest is not None and prior_package_digest != package_digest:
        raise WizardError("Исполняемый установочный комплект изменился; продолжение старого проекта остановлено.")
    if prior_package_digest is None and deployment.get("project_name"):
        raise WizardError("Журнал старого формата не связан с отпечатком установщика; автоматическое продолжение остановлено.")
    if not deployment.get("project_name"):
        deployment["project_name"] = f"erpmcpq-{uuid.uuid4().hex[:12]}"
        deployment["secret_dir"] = str((state_dir / "secrets" / deployment["project_name"]).resolve())
        deployment["compose_sha256"] = compose_digest
        deployment["package_payload_sha256"] = package_digest
        deployment["dependencies"] = "INTENT"
        save()
    project_name = deployment["project_name"]
    if not isinstance(project_name, str) or not re.fullmatch(r"erpmcpq-[0-9a-f]{12}", project_name):
        raise WizardError("Имя проекта в журнале недопустимо; сохранённое состояние не изменено.")
    secrets_root = state_dir / "secrets"
    if secrets_root.is_symlink():
        raise WizardError("Каталог секретов является ссылкой; автоматическое продолжение остановлено.")
    expected_secret_dir = secrets_root / project_name
    try:
        secret_dir = Path(deployment["secret_dir"])
    except (KeyError, TypeError, OSError) as exc:
        raise WizardError("Путь секретов в журнале повреждён; автоматическое продолжение остановлено.") from exc
    if secret_dir != expected_secret_dir:
        raise WizardError("Путь секретов не совпадает с каталогом этой установки; автоматическое продолжение остановлено.")
    if secret_dir.is_symlink():
        raise WizardError("Каталог секретов является ссылкой; автоматическое продолжение остановлено.")
    secret_dir.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name != "nt":
        secret_dir.parent.chmod(0o700)
    create_private_secrets(secret_dir)
    ensure_database_role_secrets(secret_dir)
    source_secret_dir = secret_dir / "source"
    if source_secret_dir.is_symlink():
        raise WizardError("Каталог секретов источника является ссылкой; продолжение остановлено.")
    source_secret_dir.mkdir(mode=0o700, exist_ok=True)
    if os.name != "nt":
        source_secret_dir.chmod(0o700)
    save()

    existing = run_compose(project_name, secret_dir, "ps", "--all", "--quiet").splitlines()
    if existing:
        details = run_docker(
            ["inspect", "--format",
             "{{index .Config.Labels \"com.docker.compose.project\"}} {{index .Config.Labels \"com.docker.compose.service\"}} {{.Config.Image}}",
             *existing], timeout=30,
        ).splitlines()
        expected = {"postgres": "postgres:16-alpine", "redis": "redis:7-alpine"}
        observed: dict[str, str] = {}
        for line in details:
            fields = line.split()
            if len(fields) != 3 or fields[0] != project_name or fields[1] not in expected:
                raise WizardError("Найдены контейнеры с неизвестной принадлежностью; автоматическое изменение запрещено.")
            observed[fields[1]] = fields[2]
        if any(observed.get(service) != image for service, image in expected.items()):
            raise WizardError("Найден неполный или изменённый проект инфраструктуры; автоматический повтор запрещён.")
    # `--no-recreate` allows a retry to start exact known containers or fill in
    # a partial first start without replacing an existing database container.
    run_compose(project_name, secret_dir, "up", "--detach", "--no-recreate")

    deadline = time.monotonic() + 120
    expected_services = {"postgres", "redis"}
    while time.monotonic() < deadline:
        ids = run_compose(project_name, secret_dir, "ps", "--all", "--quiet").splitlines()
        if ids:
            output = run_docker(
                ["inspect", "--format",
                 "{{index .Config.Labels \"com.docker.compose.service\"}} {{.State.Health.Status}}",
                 *ids], timeout=30,
            )
            health = {}
            for line in output.splitlines():
                fields = line.split()
                if len(fields) == 2:
                    health[fields[0]] = fields[1]
            if set(health) == expected_services and all(status == "healthy" for status in health.values()):
                deployment["dependencies"] = "READY"
                deployment["dependency_services"] = sorted(health)
                save()
                return
        time.sleep(3)
    deployment["dependencies"] = "FAILED"
    save()
    raise WizardError("PostgreSQL и Redis не перешли в состояние healthy за 120 секунд; контейнеры оставлены для безопасного разбора.")


def run_docker(
    arguments: list[str], *, timeout: int, allow_sudo: bool = True,
    include_gateway_env: bool = False,
    environment_overrides: dict[str, str] | None = None,
) -> str:
    command = ["docker", *arguments]
    assert_bound_docker_daemon()
    environment = docker_client_environment(include_gateway=include_gateway_env)
    if environment_overrides:
        environment.update(environment_overrides)
    result = subprocess.run(command, capture_output=True, text=True, timeout=timeout, env=environment)
    if (allow_sudo and _BOUND_DOCKER_TARGET is None and result.returncode
            and os.name != "nt" and shutil.which("sudo")):
        diagnostic = f"{result.stdout or ''}\n{result.stderr or ''}".lower()
        if "permission denied" in diagnostic or "permissionerror" in diagnostic:
            subprocess.run(["sudo", "-v"], timeout=60, check=True)
            result = subprocess.run(
                ["sudo", *command], capture_output=True, text=True,
                timeout=timeout, env=environment,
            )
    if result.returncode:
        raise WizardError(f"Docker не подтвердил состояние проекта (команда: {arguments[0]}).")
    return result.stdout.strip()


def read_journal(path: Path) -> dict:
    if not path.exists():
        return {"schema_version": SCHEMA_VERSION, "run_id": str(uuid.uuid4()), "stages": {}, "answers": {}}
    data = json.loads(path.read_text(encoding="utf-8"))
    if (
        not isinstance(data, dict)
        or data.get("schema_version") != SCHEMA_VERSION
        or not isinstance(data.get("answers"), dict)
        or not isinstance(data.get("stages"), dict)
    ):
        raise WizardError("Неизвестный формат журнала. Сохраните файл и обратитесь к администратору.")
    return data


def ask(text: str, *, default: str | None = None) -> str:
    suffix = f" [{default}]" if default else ""
    while True:
        value = input(f"{text}{suffix}: ").strip()
        value = value or (default or "")
        if value:
            return value
        print("Ответ обязателен. Введите значение или нажмите Ctrl+C, чтобы выйти и продолжить позже.")


def ask_deployment_label() -> str:
    while True:
        label = ask("Короткий ярлык установки (латиница, цифры, дефис; например l2-test-vmi)")
        if re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?", label):
            return label
        print("Нужен ярлык длиной до 32 символов: a-z, 0-9 и дефис; URL и секреты сюда не вводите.")


def choose(text: str, options: tuple[str, ...], default: str) -> str:
    if not options or default not in options:
        raise WizardError("У внутреннего меню отсутствует допустимый вариант по умолчанию.")
    while True:
        print(text)
        for index, option in enumerate(options, 1):
            mark = " (по умолчанию)" if option == default else ""
            print(f"  {index}. {option}{mark}")
        raw = input("Номер (Enter — вариант по умолчанию): ").strip() or str(options.index(default) + 1)
        if raw.isdigit() and 1 <= int(raw) <= len(options):
            return options[int(raw) - 1]
        print("Введите номер одного из вариантов.")


def yes_no(question: str) -> bool:
    return choose(question, ("Да", "Нет"), "Нет") == "Да"


def print_operator_handoff() -> None:
    """Explain the 1C gate and prepare a one-step-at-a-time external handoff."""
    print("\nПодключение пока не завершено. Внешние действия мастер покажет по одному.")
    print("Перед первым подключением к 1С используйте только отдельную копию, указанную в подтверждении владельца.")
    print("Подтверждение должно связывать точный HTTPS OData URL вместе с alias/path, ID копии, SHA-256 $metadata, владельца и срок действия.")
    print("Этот комплект пока не проверяет подпись, trust anchor и fingerprint: пароль 1С не запрашивайте, адрес не проверяйте и подключение оставьте BLOCKED.")
    print("Поддерживается HTTPS OData либо согласованный Windows sidecar; внутренние SQL-таблицы и запись в 1С запрещены.")
    print("Секреты не вводятся в этот мастер или его журнал. Внешние этапы можно отметить только как USER_REPORTED, не как проверенное подключение.")


def record_operator_reported_stages(journal: dict, save: Callable[[], None], status_path: Path) -> bool:
    """Record manual confirmations as claims, never as technical qualification evidence."""
    stages = journal.setdefault("stages", {})
    pending = [(stage, label) for stage, label in MANUAL_HANDOFF_STAGES if stages.get(stage) == "NOT_RUN"]
    for step_number, (stage, label) in enumerate(pending, 1):
        print(f"\nШаг {step_number} из {len(pending)}: {label}")
        for instruction in MANUAL_HANDOFF_GUIDANCE.get(stage, ()):
            print(f"  {instruction}")
        print(f"\nВручную завершили этап «{label}»?")
        print("Отметка будет USER_REPORTED (со слов оператора), не CONNECTED/AUTHENTICATED/AUTHORIZED.")
        if not yes_no("Отметить этот шаг как выполненный вручную?"):
            continue
        stages[stage] = "USER_REPORTED"
        save()
    try:
        write_status_report(status_path, journal)
    except OSError:
        print("Состояние сохранено в журнале, но сводку статусов обновить не удалось.")
        return False
    return True


def docker_target_identity() -> dict[str, str]:
    """Identify the Docker daemon that will receive every privileged command; refuse remote targets."""
    host_override = (os.environ.get("DOCKER_HOST") or "").strip()
    if host_override and (os.environ.get("DOCKER_CONTEXT") or "").strip():
        raise WizardError("Заданы одновременно DOCKER_HOST и DOCKER_CONTEXT; цель Docker неоднозначна, удалите один из них.")
    endpoint = host_override
    try:
        if not endpoint:
            endpoint = run_docker(
                ["context", "inspect", "--format", "{{.Endpoints.docker.Host}}"], timeout=15, allow_sudo=False,
            ).strip()
        daemon_id = run_docker(["info", "--format", "{{.ID}}"], timeout=20, allow_sudo=False).strip()
    except (WizardError, OSError, subprocess.SubprocessError) as exc:
        raise WizardError("Не удалось определить Docker-демон текущего сервера; запустите Docker и повторите.") from exc
    local = endpoint.startswith(("unix://", "npipe://"))
    if not local:
        parsed = urlsplit(endpoint)
        local = parsed.scheme == "tcp" and (parsed.hostname or "").lower() in {"localhost", "127.0.0.1", "::1"}
    if not local or not daemon_id:
        raise WizardError("Docker указывает не на локальный демон этого сервера; удалённые контексты запрещены.")
    return {"endpoint": endpoint, "daemon_id": daemon_id}


def bind_docker_target(approved: dict[str, str]) -> None:
    """Pin every later Docker/Compose call to the approved endpoint and daemon ID."""
    global _BOUND_DOCKER_TARGET
    _BOUND_DOCKER_TARGET = {"endpoint": approved["endpoint"], "daemon_id": approved["daemon_id"]}
    assert_bound_docker_daemon()


def docker_preflight() -> dict:
    result = {"os": platform.platform(), "python": platform.python_version(), "docker": None, "compose": None}
    if platform.system() not in {"Linux", "Windows"}:
        result["error"] = "Поддерживаются Linux и Windows с Docker в режиме Linux-контейнеров."
        return result
    if platform.system() == "Windows":
        edition = getattr(platform, "win32_edition", lambda: "")().lower()
        if "server" in edition:
            result["error"] = "Windows Server не поддерживается этим комплектом; используйте Linux-комплект на отдельном Linux-сервере."
            return result
    for command in (["docker", "--version"], ["docker", "compose", "version"]):
        try:
            environment = docker_client_environment()
            completed = subprocess.run(
                command, capture_output=True, text=True, timeout=10,
                check=True, env=environment,
            )
            value = (completed.stdout or completed.stderr).strip()
        except (OSError, subprocess.SubprocessError) as exc:
            result["error"] = f"Не найдена команда {' '.join(command)} ({type(exc).__name__})."
            return result
        if command == ["docker", "--version"]:
            result["docker"] = value
        else:
            result["compose"] = value
    try:
        info_args = ["docker", "info", "--format", "{{.OSType}}"]
        environment = docker_client_environment()
        try:
            info = subprocess.run(
                info_args, capture_output=True, text=True, timeout=15,
                check=True, env=environment,
            )
        except subprocess.CalledProcessError as exc:
            if os.name == "nt" or os.geteuid() == 0 or not shutil.which("sudo"):
                raise
            diagnostic = f"{exc.stdout or ''}\n{exc.stderr or ''}".lower()
            if "permission denied" not in diagnostic and "permissionerror" not in diagnostic:
                raise
            subprocess.run(["sudo", "-v"], timeout=60, check=True, env=environment)
            info = subprocess.run(
                ["sudo", *info_args], capture_output=True, text=True,
                timeout=15, check=True, env=environment,
            )
        result["container_os"] = info.stdout.strip()
        if result["container_os"] != "linux":
            result["error"] = "Для ERP_MCP нужны Linux-контейнеры. Переключите Docker и повторите запуск."
    except (OSError, subprocess.SubprocessError) as exc:
        if platform.system() == "Windows":
            result["error"] = "Запустите Docker Desktop в режиме Linux-контейнеров и повторите проверку."
        else:
            result["error"] = "Docker Engine не отвечает. Запустите службу Docker и повторите проверку."
    free_gib = shutil.disk_usage(Path.home()).free / (1024**3)
    result["free_disk_gib"] = round(free_gib, 1)
    if free_gib < 10 and "error" not in result:
        result["error"] = "Для продолжения требуется не менее 10 ГиБ свободного места."
    return result


def collect_plan(journal: dict, save: Callable[[], None], state_dir: Path) -> None:
    answers = journal["answers"]
    if not answers.get("target_class"):
        target_class = choose(
            "Какую среду готовим?", ("L1 — синтетическая демонстрация", "L2 — отдельная тестовая копия 1С"),
            "L2 — отдельная тестовая копия 1С",
        )
        if target_class.startswith("L1"):
            raise WizardError(
                "Этот комплект пока настраивает только инфраструктуру для L2. "
                "Синтетический L1 запускается отдельными средствами и не входит в архивы визарда."
            )
        answers["target_class"] = target_class
        save()
    elif answers["target_class"].startswith("L1"):
        raise WizardError(
            "В сохранённом журнале выбран L1, который этот комплект не устанавливает. "
            "Создайте отдельный каталог состояния и выберите L2, либо используйте комплект синтетического стенда."
        )
    if answers["target_class"].startswith("L2"):
        detected_host = platform.node().strip()
        if not detected_host:
            raise WizardError("Не удалось определить имя текущего сервера; выбор узла не подтверждён.")
        if not answers.get("gateway_name"):
            print(f"Визард запущен на сервере: {detected_host}")
            if not yes_no("Это назначенный вами сервер для изолированной подготовки ERP_MCP? Сейчас мастер поднимет только PostgreSQL/Redis и не подключается к 1С."):
                raise WizardError("Подготовка инфраструктуры остановлена на неутверждённом сервере.")
            answers["gateway_name"] = detected_host
            save()
        elif answers["gateway_name"].casefold() != detected_host.casefold():
            raise WizardError("Журнал создан на другом сервере; продолжение на этом узле запрещено.")
        target = docker_target_identity()
        bound = answers.get("docker_target")
        if bound is None:
            answers["docker_target"] = target
            save()
        elif bound != target:
            raise WizardError("Docker-демон изменился с момента подтверждения сервера; продолжение запрещено.")
        bind_docker_target(answers["docker_target"])
        if not answers.get("state_dir"):
            answers["state_dir"] = str(state_dir)
            save()
    if not answers.get("deployment_label"):
        answers["deployment_label"] = ask_deployment_label()
        save()
    if answers["target_class"].startswith("L2"):
        topology = answers.setdefault("topology", {})
        if not isinstance(topology, dict):
            raise WizardError("Раздел топологии в журнале повреждён; создайте новый каталог состояния.")
        if journal.get("stages", {}).get("dependencies") == "EXTERNAL_REQUIRED":
            if yes_no("Подключение внешних PostgreSQL/Redis пока не поддерживается. Изменить план на локальные контейнеры?"):
                topology.clear()
                save()
        if not topology:
            save()
        questions = (
            ("postgres", "Где будет PostgreSQL?", ("На этом сервере, только во внутренней сети", "Отдельный управляемый сервер в закрытой сети"), "На этом сервере, только во внутренней сети"),
            ("redis", "Где будет Redis?", ("На этом сервере, только во внутренней сети", "Отдельный управляемый сервер в закрытой сети"), "На этом сервере, только во внутренней сети"),
            ("one_c_adapter", "Как подключается 1С?", ("HTTPS OData публикация (рекомендуется)", "Отдельный Windows sidecar, согласованный с владельцем 1С"), "HTTPS OData публикация (рекомендуется)"),
            ("one_c_network", "Как тестовая 1С будет доступна из шлюза?", ("Через HTTPS OData по разрешённому приватному маршруту (рекомендуется)", "Через согласованный VPN/закрытый маршрут", "Маршрут ещё не подготовлен"), "Через HTTPS OData по разрешённому приватному маршруту (рекомендуется)"),
            ("admin_and_idp", "Где будут Admin UI и провайдер учётных записей?", ("Отдельный HTTPS адрес и корпоративный IdP", "Ещё не подготовлены"), "Отдельный HTTPS адрес и корпоративный IdP"),
            ("tunnel_client_host", "На каком узле будет работать OpenAI tunnel-client?", ("На отдельном закрытом узле, который видит MCP gateway и имеет исходящий HTTPS (рекомендуется)", "На этом gateway host, если он сможет обращаться к внутреннему MCP endpoint", "Узел ещё не выбран"), "На отдельном закрытом узле, который видит MCP gateway и имеет исходящий HTTPS (рекомендуется)"),
        )
        for key, prompt, options, default in questions:
            if key not in topology:
                topology[key] = choose(prompt, options, default)
                save()
    journal["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    journal["stages"]["plan"] = "READY"
    for stage, _label in REPORT_STAGES:
        journal["stages"].setdefault(stage, "NOT_RUN")


def install_tunnel_client_if_selected(
    journal: dict, save: Callable[[], None], state_dir: Path,
) -> None:
    topology = journal.get("answers", {}).get("topology", {})
    selected_host = topology.get("tunnel_client_host") if isinstance(topology, dict) else None
    if not isinstance(selected_host, str) or not selected_host.startswith("На этом gateway host"):
        return
    if journal.get("stages", {}).get("tunnel_client_install") == "INSTALLED":
        return
    print("\nВы выбрали этот gateway-host для OpenAI tunnel-client.")
    print("Сейчас можно установить бинарный файл v0.0.21 с проверкой SHA-256; клиент не запускается и ключ не требуется.")
    if not yes_no("Установить OpenAI tunnel-client на этот сервер сейчас?"):
        journal["stages"]["tunnel_client_install"] = "NOT_RUN"
        save()
        return
    installer = PACKAGE_ROOT / "install_tunnel_client.py"
    if not installer.is_file():
        raise WizardError("В пакете отсутствует standalone tunnel-client installer; установка не запускалась.")
    journal["stages"]["tunnel_client_install"] = "IN_PROGRESS"
    save()
    result = subprocess.run(
        [sys.executable, str(installer), "--state-dir", str(state_dir)],
        capture_output=True, text=True, timeout=300, check=False,
    )
    if result.returncode != 0:
        journal["stages"]["tunnel_client_install"] = "FAILED"
        save()
        print("Установить tunnel-client не удалось; безопасное состояние записано, клиент не запускается.")
        return
    digest_match = re.search(r"^SHA-256 verified: ([a-f0-9]{64})$", result.stdout, re.MULTILINE)
    if digest_match is None:
        journal["stages"]["tunnel_client_install"] = "FAILED"
        save()
        print("Клиент сообщил успех, но его SHA-256 не удалось подтвердить в ответе установщика; этап оставлен незавершённым.")
        return
    journal["stages"]["tunnel_client_install"] = "INSTALLED"
    deployment = journal.setdefault("deployment", {})
    deployment["tunnel_client_version"] = "v0.0.21"
    deployment["tunnel_client_archive_sha256"] = digest_match.group(1)
    save()
    print("tunnel-client v0.0.21 установлен; версия и SHA-256 подтверждены. Tunnel, runtime key и клиент не запускались.")


def main() -> int:
    if sys.version_info < (3, 12):
        print("Нужен Python версии 3.12 или новее.", file=sys.stderr)
        return 2
    parser = argparse.ArgumentParser(description="Guided ERP_MCP remote qualification setup")
    parser.add_argument("--state-dir", type=Path, default=DEFAULT_STATE, help="Private directory for non-secret resume journal")
    args = parser.parse_args()
    try:
        verify_runtime_source_bundle()
        state_dir = secure_directory(args.state_dir)
        journal_path = state_dir / "wizard-journal.json"
        with exclusive_lock(state_dir / "wizard.lock"):
            journal = read_journal(journal_path)

            def save() -> None:
                journal["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
                write_journal(journal_path, journal)

            print("ERP_MCP — мастер подготовки отдельной среды квалификации")
            print("Мастер не принимает пароль от 1С, токены OpenAI, DSN или данные бухгалтерии.")
            print("Gateway image будет только собран по запросу; gateway, миграции и источники 1С не запускаются.")
            collect_plan(journal, save, state_dir)
            journal["stages"]["preflight"] = "IN_PROGRESS"
            write_journal(journal_path, journal)
            print("\nШаг 1: проверка сервера")
            preflight = docker_preflight()
            preflight["overall_status"] = "PRECHECK_ONLY" if "error" not in preflight else "BLOCKED"
            journal["preflight"] = preflight
            journal["stages"]["preflight"] = "READY" if "error" not in preflight else "FAILED"
            write_journal(journal_path, journal)
            write_status_report(state_dir / "qualification-status.md", journal)
            print(json.dumps(preflight, ensure_ascii=False, indent=2))
            if "error" in preflight:
                print("\nУстановка не запускалась. Исправьте указанную причину и запустите мастер повторно.")
                print(f"Сводка этапов: {state_dir / 'qualification-status.md'}")
                return 2
            topology = journal["answers"].get("topology", {})
            external_dependencies = [
                key for key in ("postgres", "redis")
                if isinstance(topology, dict)
                and key in topology
                and not str(topology[key]).startswith("На этом сервере")
            ]
            if external_dependencies:
                journal["stages"]["dependencies"] = "EXTERNAL_REQUIRED"
                journal["overall_status"] = "WAITING_FOR_EXTERNAL_DEPENDENCIES"
                write_journal(journal_path, journal)
                write_status_report(state_dir / "qualification-status.md", journal)
                print("Локальные контейнеры не запускаются: в плане выбраны внешние PostgreSQL/Redis.")
                print("Подключение внешних сервисов ещё не автоматизировано; секреты и адреса в журнал не запрашиваются.")
                print(f"Журнал без секретов: {journal_path}")
                print(f"Сводка этапов: {state_dir / 'qualification-status.md'}")
                return 3
            print("\nШаг 2: поднять отдельные внутренние PostgreSQL и Redis для этой квалификационной установки?")
            print("Они будут размещены в закрытой Docker-сети; порты базы и Redis не публикуются на хосте.")
            if not yes_no("Продолжить установку этих двух компонентов?"):
                journal["stages"]["dependencies"] = "NOT_RUN"
                write_journal(journal_path, journal)
                write_status_report(state_dir / "qualification-status.md", journal)
                print("Установка зависимостей не запускалась. Сохранённый план можно продолжить позже.")
                print(f"Журнал без секретов: {journal_path}")
                print(f"Сводка этапов: {state_dir / 'qualification-status.md'}")
                return 3
            journal["stages"]["dependencies"] = "IN_PROGRESS"
            write_journal(journal_path, journal)
            write_status_report(state_dir / "qualification-status.md", journal)
            provision_private_dependencies(journal, save, state_dir)
            journal["stages"]["dependencies"] = "READY"
            journal["overall_status"] = "PRIVATE_DEPENDENCIES_READY"
            write_journal(journal_path, journal)
            try:
                write_status_report(state_dir / "qualification-status.md", journal)
                report_written = True
            except OSError:
                report_written = False
            if journal["stages"].get("gateway_image") != "IMAGE_READY":
                print("\nШаг 3: можно собрать gateway image из проверенных файлов runtime/.")
                print("Образ не запускается; он не подключается к базе, IdP, 1С, OpenAI или ChatGPT.")
                if yes_no("Собрать gateway image на этом сервере сейчас?"):
                    journal["stages"]["gateway_image"] = "IN_PROGRESS"
                    write_journal(journal_path, journal)
                    write_status_report(state_dir / "qualification-status.md", journal)
                    try:
                        build_gateway_image(journal, save, state_dir / "secrets" / journal["deployment"]["project_name"])
                    except (WizardError, OSError, subprocess.SubprocessError):
                        journal["stages"]["gateway_image"] = "FAILED"
                        write_journal(journal_path, journal)
                        write_status_report(state_dir / "qualification-status.md", journal)
                        raise
                    journal["stages"]["gateway_image"] = "IMAGE_READY"
                    journal["overall_status"] = "GATEWAY_IMAGE_READY"
                    write_journal(journal_path, journal)
                    write_status_report(state_dir / "qualification-status.md", journal)
                else:
                    journal["stages"]["gateway_image"] = "NOT_RUN"
                    write_journal(journal_path, journal)
                    write_status_report(state_dir / "qualification-status.md", journal)
            image_ready = journal["stages"].get("gateway_image") == "IMAGE_READY"
            if image_ready:
                journal["overall_status"] = "GATEWAY_IMAGE_READY"
                write_journal(journal_path, journal)
                write_status_report(state_dir / "qualification-status.md", journal)
                if journal["stages"].get("database_schema") != "READY":
                    print("\nШаг 4: создать ограниченные роли и применить штатные миграции к новой изолированной базе?")
                    print("Пароли ролей создаются один раз в закрытом каталоге; в журнал и вывод они не попадают.")
                    print("Миграции выполняются только для этого нового Docker-проекта, не для существующей базы 1С.")
                    if yes_no("Подготовить роли и схему PostgreSQL сейчас?"):
                        operations = journal.setdefault("operations", {})
                        if not isinstance(operations, dict):
                            raise WizardError("Раздел операций журнала повреждён; миграции не запускались.")
                        history = operations.setdefault("database_schema", [])
                        if not isinstance(history, list):
                            raise WizardError("История миграций повреждена; миграции не запускались.")
                        image_id = journal.get("deployment", {}).get("gateway_image_id")
                        if not isinstance(image_id, str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", image_id):
                            raise WizardError("Нельзя применить миграции без подтверждённого gateway image.")
                        operation = {
                            "operation_id": uuid.uuid4().hex,
                            "state": "INTENT",
                            "image_id": image_id,
                            "expected": "create restricted roles and apply tracked migrations to the new isolated database",
                        }
                        history.append(operation)
                        del history[:-20]
                        journal["stages"]["database_schema"] = "IN_PROGRESS"
                        save()
                        write_status_report(state_dir / "qualification-status.md", journal)
                        secret_dir = state_dir / "secrets" / journal["deployment"]["project_name"]
                        try:
                            bootstrap_database_roles(journal["deployment"]["project_name"], secret_dir)
                            migrate_qualification_database(journal["deployment"]["project_name"], image_id, secret_dir)
                        except (WizardError, OSError, subprocess.SubprocessError):
                            journal["stages"]["database_schema"] = "FAILED"
                            operation["state"] = "OBSERVED"
                            operation["outcome"] = "NOT_READY"
                            save()
                            write_status_report(state_dir / "qualification-status.md", journal)
                            print("Подготовка ролей или миграции завершились ошибкой; секреты и сырой вывод не показаны.")
                        else:
                            journal["stages"]["database_schema"] = "READY"
                            journal["overall_status"] = "DATABASE_SCHEMA_READY"
                            operation["state"] = "OBSERVED"
                            operation["outcome"] = "ROLE_BOOTSTRAP_AND_MIGRATIONS_EXITED_ZERO"
                            save()
                            write_status_report(state_dir / "qualification-status.md", journal)
                            print("Команда штатных миграций завершилась с кодом 0 для изолированной базы.")
                    else:
                        journal["stages"]["database_schema"] = "NOT_RUN"
                        save()
                        write_status_report(state_dir / "qualification-status.md", journal)
                if journal["stages"].get("gateway_config") != "CONFIG_VALIDATED":
                    print("\nШаг 5: можно проверить production-настройки gateway по настоящей модели Settings.")
                    print("Проверка создаёт одноразовый контейнер, не подключается к БД/IdP/1С и не запускает gateway service.")
                    print("Она использует BAG_* значения среды запуска; значения не печатаются и не сохраняются в журнал.")
                    if yes_no("Проверить переданные в защищённой среде настройки gateway сейчас?"):
                        deployment = journal.get("deployment", {})
                        image_id = deployment.get("gateway_image_id") if isinstance(deployment, dict) else None
                        if not isinstance(image_id, str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", image_id):
                            raise WizardError("Нельзя проверить конфигурацию без подтверждённого ID gateway image.")
                        operations = journal.setdefault("operations", {})
                        if not isinstance(operations, dict):
                            raise WizardError("Раздел операций журнала повреждён; проверка gateway не запускалась.")
                        history = operations.setdefault("gateway_config", [])
                        if not isinstance(history, list):
                            raise WizardError("История проверки gateway повреждена; проверка не запускалась.")
                        operation = {
                            "operation_id": uuid.uuid4().hex,
                            "state": "INTENT",
                            "image_id": image_id,
                            "expected": "production Settings accepts explicit config; no gateway start or network calls",
                        }
                        history.append(operation)
                        del history[:-20]
                        journal["stages"]["gateway_config"] = "IN_PROGRESS"
                        save()
                        write_status_report(state_dir / "qualification-status.md", journal)
                        try:
                            validate_gateway_configuration(
                                journal["deployment"]["project_name"], image_id,
                                state_dir / "secrets" / journal["deployment"]["project_name"],
                            )
                        except (WizardError, OSError, subprocess.SubprocessError):
                            journal["stages"]["gateway_config"] = "FAILED"
                            operation["state"] = "OBSERVED"
                            operation["outcome"] = "NOT_VALIDATED"
                            save()
                            write_status_report(state_dir / "qualification-status.md", journal)
                            print("Конфигурация не прошла проверку Settings; значения и диагностика не выводились. Gateway не запущен.")
                        else:
                            journal["stages"]["gateway_config"] = "CONFIG_VALIDATED"
                            operation["state"] = "OBSERVED"
                            operation["outcome"] = "CONFIG_VALIDATED"
                            save()
                            write_status_report(state_dir / "qualification-status.md", journal)
                            print("Структура production-настроек принята Settings. БД/IdP/1С и работа gateway не проверялись.")
                if (
                    journal["stages"].get("dependencies") == "READY"
                    and journal["stages"].get("database_schema") == "READY"
                    and journal["stages"].get("gateway_config") == "CONFIG_VALIDATED"
                ):
                    print("\nШаг 6: gateway можно запустить только в этом изолированном Compose-проекте.")
                    print("Он привязан к 127.0.0.1; PostgreSQL/Redis остаются во внутренней сети. Запуск не проверяет OAuth или 1С.")
                    secret_dir = state_dir / "secrets" / journal["deployment"]["project_name"]
                    try:
                        already_running = ensure_gateway_service(
                            journal, save, secret_dir,
                            state_dir / "qualification-status.md", allow_start=False,
                        )
                    except (WizardError, OSError, subprocess.SubprocessError):
                        write_status_report(state_dir / "qualification-status.md", journal)
                        raise
                    if not already_running:
                        if yes_no("Запустить проверенный gateway-контейнер сейчас? Это запускает приложение на loopback."):
                            try:
                                ensure_gateway_service(
                                    journal, save, secret_dir,
                                    state_dir / "qualification-status.md", allow_start=True,
                                )
                            except (WizardError, OSError, subprocess.SubprocessError):
                                write_status_report(state_dir / "qualification-status.md", journal)
                                raise
                        else:
                            save()
                    write_status_report(state_dir / "qualification-status.md", journal)
            install_tunnel_client_if_selected(journal, save, state_dir)
            if journal["stages"].get("gateway") == "INSTALLED":
                print("\nGateway-контейнер работает в этом изолированном проекте; OAuth, Admin sign-in, 1С и OpenAI ещё не квалифицированы.")
            else:
                print("\nGateway service не запущен; PostgreSQL/Redis и возможная проверка конфигурации не подтверждают внешние подключения.")
            print("Дальше нужны внешний HTTPS/OIDC адрес, отдельная тестовая копия 1С с разрешением владельца и настройки OpenAI workspace.")
            if image_ready:
                if journal["stages"].get("database_schema") == "READY":
                    print("Ограниченные роли и штатные миграции подготовлены в закрытой базе этого проекта.")
                    if journal["stages"].get("gateway") == "INSTALLED":
                        print("Точный gateway image запущен по подтверждённому image ID; это не подтверждает OAuth, 1С или права.")
                    else:
                        print("Образ gateway собран по source manifest; запуск сервиса остаётся NOT_RUN.")
                else:
                    print("Образ gateway собран и проверен по source manifest, но не запущен. Результат: GATEWAY_IMAGE_READY.")
            else:
                print("Образ gateway не собран. Результат: PRIVATE_DEPENDENCIES_READY.")
            print("Это не готовое подключение и не разрешение на производство.")
            print_operator_handoff()
            report_written = record_operator_reported_stages(
                journal, save, state_dir / "qualification-status.md",
            )
            print(f"Журнал без секретов: {journal_path}")
            if report_written:
                print(f"Сводка этапов: {state_dir / 'qualification-status.md'}")
            else:
                print("Не удалось обновить сводку этапов; актуальное состояние сохранено в журнале.")
            return 3
    except (WizardError, OSError, json.JSONDecodeError, subprocess.SubprocessError) as exc:
        print(f"Мастер остановлен безопасно: {exc}", file=sys.stderr)
        return 2
    except (EOFError, KeyboardInterrupt):
        print(
            f"\nВвод прерван. Сохранённый прогресс: {args.state_dir.expanduser()} — продолжите следующим запуском.",
            file=sys.stderr,
        )
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
