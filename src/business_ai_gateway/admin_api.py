from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import time
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from mcp.server.auth.provider import AccessToken
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, RedirectResponse

from .admin_access import explain_access
from .admin_mutations import (
    AdminActor,
    AdminConflict,
    AdminMutationService,
    AdminNotFound,
    AdminValidationError,
)
from .admin_probe import (
    AdminSourceProbe,
    SourceEgressDenied,
    SourceEgressPolicy,
    safe_capability_summary,
)
from .admin_session import AdminSessionManager
from .auth import JWTTokenVerifier
from .capability_client import CapabilityObserverUnavailable
from .compatibility import CapabilityUnsupported
from .models import source_from_record
from .principal import claim_groups
from .rate_limit import RateLimitExceeded
from .settings import Settings
from .phase2.change_ledger._common import LedgerError, Scope
from .phase2.intake_extraction import (
    ExtractionResult,
    UploadFormat,
    extract_manual_fields,
    extract_upload,
)
from .phase2.safe_parser import ParseLimits

_INTAKE_LIMITS = ParseLimits(
    max_input_bytes=2_000_000,
    max_members=100,
    max_member_uncompressed=8_000_000,
    max_total_uncompressed=16_000_000,
    max_rows=20_000,
    max_cells=5_000,
    max_total_text_chars=250_000,
    deadline_seconds=3.0,
)
_INTAKE_MAX_BODY_BYTES = 2_000_000

ADMIN_ROLES = frozenset(
    {"PLATFORM_ADMIN", "SOURCE_ADMIN", "ACCESS_ADMIN", "PROFILE_ADMIN", "AUDITOR"}
)


def _json_value(value: Any) -> Any:
    if isinstance(value, (datetime, date, UUID)):
        return str(value)
    if isinstance(value, dict):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    return value


def _json_record(row) -> dict[str, Any]:
    result = {}
    for key, value in dict(row).items():
        if isinstance(value, str) and (key.endswith("_json") or key == "capabilities"):
            value = json.loads(value)
        result[str(key)] = _json_value(value)
    return result


def _request_id(request: Request) -> UUID:
    cached = getattr(request.state, "admin_request_id", None)
    if cached is not None:
        return cached
    raw = request.headers.get("x-request-id")
    if raw:
        try:
            value = UUID(raw)
            request.state.admin_request_id = value
            return value
        except ValueError:
            pass
    value = uuid4()
    request.state.admin_request_id = value
    return value


async def _json_body(request: Request) -> dict[str, Any]:
    try:
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > 256_000:
                raise AdminValidationError("request body exceeds 256 KB")
        body = json.loads(raw)
    except Exception as exc:
        raise AdminValidationError("request body must be valid JSON") from exc
    if not isinstance(body, dict):
        raise AdminValidationError("request body must be a JSON object")
    text_fields = {"reason", "principal_kind", "principal_id", "source_id", "company_id",
        "role_name", "role_id", "capability_key", "base_url", "username_secret_ref", "password_secret_ref",
        "display_name", "external_ref", "profile_id", "preset_id", "profile_name", "entity_set",
        "company_property", "literal_kind", "canonical_concept", "metadata_fingerprint", "expires_at",
        "legal_name", "country_code"}
    nullable = {"company_id", "expires_at", "legal_name", "country_code"}
    if request.scope.get("path") == "/admin/v1/platform-role-bindings":
        nullable.add("source_id")
    for key in text_fields & body.keys():
        if not isinstance(body[key], str) and not (key in nullable and body[key] is None):
            raise AdminValidationError("invalid text field")
    if "expected_version" in body and (
        not isinstance(body["expected_version"], int) or isinstance(body["expected_version"], bool)
    ):
        raise AdminValidationError("invalid expected version")
    return body


async def _bounded_body(request: Request, limit: int) -> bytes:
    """Read one bounded request body; callers authenticate and authorize first."""
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            if int(declared) < 0 or int(declared) > limit:
                raise AdminValidationError("request body exceeds configured limit")
        except ValueError as exc:
            raise AdminValidationError("invalid content length") from exc
    body = bytearray()
    async for chunk in request.stream():
        if len(chunk) > limit - len(body):
            raise AdminValidationError("request body exceeds configured limit")
        body.extend(chunk)
    return bytes(body)


def _intake_result(result: ExtractionResult) -> dict[str, Any]:
    """Serialize only the explicit review fields; dataclass reprs remain redacted."""
    return {
        "state": result.state.value,
        "code": result.code,
        "source_sha256": result.source_sha256,
        "source_format": result.source_format.value,
        # The preview routes do not currently receive a persistent,
        # company-scoped entity directory. Never imply that raw labels matched.
        "entity_directory": {
            "state": "NOT_CONFIGURED",
            "code": "ENTITY_DIRECTORY_NOT_CONFIGURED",
        },
        "fields": [
            {
                "value": value.text,
                "state": value.state.value,
                "materiality": "UNCLASSIFIED",
                "review_required": True,
                "provenance": {
                    "source_sha256": value.provenance.source_sha256,
                    "source_format": value.provenance.source_format.value,
                    "sheet_name": value.provenance.sheet_name,
                    "row_number": value.provenance.row_number,
                    "column_number": value.provenance.column_number,
                    "field_key": value.provenance.field_key,
                },
            }
            for value in result.values
        ],
        "proposal_allowed": False,
        "apply_allowed": False,
    }


def _boolean(body, key, default):
    value = body.get(key, default)
    if not isinstance(value, bool):
        raise AdminValidationError("boolean field required")
    return value


@dataclass(frozen=True, slots=True)
class AdminRoleBinding:
    role_name: str
    source_id: str | None


@dataclass(frozen=True, slots=True)
class AdminContext:
    token: AccessToken
    groups: frozenset[str]
    bindings: tuple[AdminRoleBinding, ...]
    session_id: str | None = None
    csrf_token: str | None = None
    page_limit: int | None = None
    page_offset: int = 0
    selected_source: str | None = None

    def has_role(self, *roles: str) -> bool:
        allowed = set(roles)
        return any(binding.role_name in allowed for binding in self.bindings)

    def source_scope(self, *roles: str) -> set[str] | None:
        allowed = set(roles) if roles else set(ADMIN_ROLES)
        matching = [binding for binding in self.bindings if binding.role_name in allowed]
        if not matching:
            return set()
        if any(binding.source_id is None for binding in matching):
            return None
        return {
            binding.source_id
            for binding in matching
            if binding.source_id is not None
        }

    def can_admin_source(self, source_id: str, *roles: str) -> bool:
        scope = self.source_scope(*roles)
        return scope is None or source_id in scope


class AdminRepository:
    def __init__(self, db):
        self.db = db

    async def visible_target(self, ctx, target_kind, target_id):
        queries = {
            "grant": ("SELECT source_id FROM bag.access_grants WHERE grant_id=$1", ("PLATFORM_ADMIN", "ACCESS_ADMIN")),
            "assignment": ("SELECT source_id FROM bag.business_role_assignments WHERE assignment_id=$1", ("PLATFORM_ADMIN", "ACCESS_ADMIN")),
            "override": ("SELECT source_id FROM bag.capability_overrides WHERE override_id=$1", ("PLATFORM_ADMIN", "ACCESS_ADMIN")),
            "profile": ("SELECT source_id FROM bag.semantic_profiles WHERE profile_id=$1", ("PLATFORM_ADMIN", "PROFILE_ADMIN")),
        }
        sql, roles = queries[target_kind]
        row = await self.db.require_pool().fetchrow(sql, target_id)
        return row is not None and ctx.can_admin_source(row["source_id"], *roles)

    async def resolve_bindings(
        self, subject: str, groups: frozenset[str]
    ) -> tuple[AdminRoleBinding, ...]:
        rows = await self.db.require_pool().fetch(
            """
            SELECT DISTINCT role_name, source_id
            FROM bag.platform_role_bindings
            WHERE revoked_at IS NULL
              AND (expires_at IS NULL OR expires_at > now())
              AND (
                    (principal_kind='subject' AND principal_id=$1)
                 OR (principal_kind='group' AND principal_id=ANY($2::text[]))
              )
            ORDER BY role_name, source_id NULLS FIRST
            """,
            subject,
            list(groups),
        )
        return tuple(
            AdminRoleBinding(role_name=row["role_name"], source_id=row["source_id"])
            for row in rows
        )

    async def _scoped_rows(
        self,
        *,
        ctx: AdminContext,
        roles: tuple[str, ...],
        global_sql: str,
        scoped_sql: str,
        limit: int,
    ) -> list[dict[str, Any]]:
        scope = ctx.source_scope(*roles)
        if ctx.selected_source:
            scope = {ctx.selected_source} if scope is None or ctx.selected_source in scope else set()
        if scope == set():
            return []
        pool = self.db.require_pool()
        if ctx.page_limit is not None:
            limit = ctx.page_limit + 1
        if scope is None:
            rows = await pool.fetch(global_sql + " OFFSET $2", limit, ctx.page_offset) if ctx.page_limit is not None else await pool.fetch(global_sql, limit)
        else:
            rows = await pool.fetch(scoped_sql + " OFFSET $3", sorted(scope), limit, ctx.page_offset) if ctx.page_limit is not None else await pool.fetch(scoped_sql, sorted(scope), limit)
        return [_json_record(row) for row in rows]

    async def list_sources(self, ctx: AdminContext) -> list[dict[str, Any]]:
        return await self._scoped_rows(
            ctx=ctx,
            roles=tuple(ADMIN_ROLES),
            global_sql="""
                SELECT source_id, project, kind, display_name, read_only, enabled,
                       platform_version_hint, row_version, created_at, updated_at
                FROM bag.sources ORDER BY source_id LIMIT $1
            """,
            scoped_sql="""
                SELECT source_id, project, kind, display_name, read_only, enabled,
                       platform_version_hint, row_version, created_at, updated_at
                FROM bag.sources
                WHERE source_id=ANY($1::text[])
                ORDER BY source_id LIMIT $2
            """,
            limit=500,
        )

    async def source_detail(
        self, ctx: AdminContext, source_id: str
    ) -> dict[str, Any] | None:
        if not ctx.can_admin_source(source_id):
            return None
        row = await self.db.require_pool().fetchrow(
            """
            SELECT source_id, project, kind, display_name, base_url,
                   username_secret_ref, password_secret_ref, read_only, enabled,
                   tags, entity_allow_patterns, entity_deny_patterns,
                   platform_version_hint, fallback_kind, fallback_base_url,
                   row_version, created_at, updated_at
            FROM bag.sources WHERE source_id=$1
            """,
            source_id,
        )
        return _json_record(row) if row is not None else None

    async def tenant_for_source(self, ctx: AdminContext, source_id: str) -> str | None:
        """Return only the explicitly registered tenant for an authorized source."""
        if not ctx.can_admin_source(source_id):
            return None
        row = await self.db.require_pool().fetchrow(
            "SELECT tenant_id FROM bag.sources WHERE source_id=$1 AND enabled=true",
            source_id,
        )
        return row["tenant_id"] if row is not None else None

    async def ledger_scope_for_company(
        self, ctx: AdminContext, company_id: UUID
    ) -> tuple[str, str] | None:
        """Resolve ledger keys only after current source-role and exact-company checks."""
        if not isinstance(ctx.token.subject, str) or not ctx.token.subject:
            return None
        row = await self.db.require_pool().fetchrow(
            """SELECT s.source_id, s.tenant_id, c.ledger_company_id,
                      EXISTS (
                        SELECT 1 FROM bag.access_grants a
                        WHERE a.effect='allow' AND a.revoked_at IS NULL
                          AND (a.expires_at IS NULL OR a.expires_at>now())
                          AND (a.source_id=s.source_id OR a.all_sources)
                          AND (a.company_id IS NULL OR a.company_id=c.company_id)
                          AND ((a.principal_kind='subject' AND a.principal_id=$2)
                            OR (a.principal_kind='group' AND a.principal_id=ANY($3::text[])))
                      ) AS has_allow,
                      EXISTS (
                        SELECT 1 FROM bag.access_grants a
                        WHERE a.effect='deny' AND a.revoked_at IS NULL
                          AND (a.expires_at IS NULL OR a.expires_at>now())
                          AND (a.source_id=s.source_id OR a.all_sources)
                          AND (a.company_id IS NULL OR a.company_id=c.company_id)
                          AND ((a.principal_kind='subject' AND a.principal_id=$2)
                            OR (a.principal_kind='group' AND a.principal_id=ANY($3::text[])))
                      ) AS has_deny
               FROM bag.sources AS s
               JOIN bag.companies AS c ON c.source_id=s.source_id
               WHERE c.company_id=$1
                 AND s.enabled=true AND c.enabled=true""",
            company_id,
            ctx.token.subject,
            sorted(ctx.groups),
        )
        if row is not None:
            # Do not trust the role-binding snapshot attached during authentication: a
            # binding can be revoked while a ledger read is in flight. This method is
            # called both before and after each read, so re-resolve it from the registry.
            bindings = await self.resolve_bindings(ctx.token.subject, ctx.groups)
            allowed_roles = {"PLATFORM_ADMIN", "SOURCE_ADMIN", "ACCESS_ADMIN", "AUDITOR"}
            matching = [binding for binding in bindings if binding.role_name in allowed_roles]
            global_admin = any(binding.source_id is None for binding in matching)
            source_admin = any(binding.source_id == row["source_id"] for binding in matching)
            if not matching or not (global_admin or source_admin):
                return None
        if (row is None or not row["has_allow"] or row["has_deny"]
                or row["tenant_id"] is None or row["ledger_company_id"] is None):
            return None
        return row["tenant_id"], row["ledger_company_id"]

    async def source_model(self, ctx: AdminContext, source_id: str):
        if not ctx.can_admin_source(source_id):
            return None
        row = await self.db.require_pool().fetchrow(
            "SELECT * FROM bag.sources WHERE source_id=$1 AND enabled=true",
            source_id,
        )
        return source_from_record(row) if row is not None else None

    async def company_detail(
        self, ctx: AdminContext, company_id: UUID
    ) -> dict[str, Any] | None:
        row = await self.db.require_pool().fetchrow(
            """
            SELECT company_id, source_id, external_ref, display_name, legal_name,
                   country_code, enabled, is_default, row_version,
                   created_at, updated_at
            FROM bag.companies WHERE company_id=$1
            """,
            company_id,
        )
        if row is None or not ctx.can_admin_source(row["source_id"]):
            return None
        return _json_record(row)

    async def list_companies(self, ctx: AdminContext) -> list[dict[str, Any]]:
        return await self._scoped_rows(
            ctx=ctx,
            roles=tuple(ADMIN_ROLES),
            global_sql="""
                SELECT company_id, source_id, external_ref, display_name, legal_name,
                       country_code, enabled, is_default, row_version, created_at, updated_at
                FROM bag.companies
                ORDER BY source_id, display_name, company_id LIMIT $1
            """,
            scoped_sql="""
                SELECT company_id, source_id, external_ref, display_name, legal_name,
                       country_code, enabled, is_default, row_version, created_at, updated_at
                FROM bag.companies
                WHERE source_id=ANY($1::text[])
                ORDER BY source_id, display_name, company_id LIMIT $2
            """,
            limit=1000,
        )

    async def list_capabilities(self, ctx: AdminContext) -> list[dict[str, Any]]:
        return await self._scoped_rows(
            ctx=ctx,
            roles=tuple(ADMIN_ROLES),
            global_sql="""
                SELECT source_id, discovered_at, metadata_fingerprint, platform_version,
                       compatibility_status, adapter_profile, metadata_supported,
                       json_supported, atom_supported, expand_supported, entity_set_count,
                       previous_metadata_fingerprint, drift_status, drift_detected_at,
                       drift_acknowledged_at, register_capabilities_json
                FROM bag.source_capabilities ORDER BY source_id LIMIT $1
            """,
            scoped_sql="""
                SELECT source_id, discovered_at, metadata_fingerprint, platform_version,
                       compatibility_status, adapter_profile, metadata_supported,
                       json_supported, atom_supported, expand_supported, entity_set_count,
                       previous_metadata_fingerprint, drift_status, drift_detected_at,
                       drift_acknowledged_at, register_capabilities_json
                FROM bag.source_capabilities
                WHERE source_id=ANY($1::text[])
                ORDER BY source_id LIMIT $2
            """,
            limit=500,
        )

    async def list_grants(self, ctx: AdminContext) -> list[dict[str, Any]]:
        return await self._scoped_rows(
            ctx=ctx,
            roles=("PLATFORM_ADMIN", "ACCESS_ADMIN", "AUDITOR"),
            global_sql="""
                SELECT grant_id, principal_kind, principal_id, source_id, all_sources,
                       company_id, effect, expires_at, revoked_at, created_at,
                       row_version, created_by_subject, create_reason,
                       revoked_by_subject, revoke_reason
                FROM bag.access_grants
                ORDER BY created_at DESC, grant_id LIMIT $1
            """,
            scoped_sql="""
                SELECT grant_id, principal_kind, principal_id, source_id, all_sources,
                       company_id, effect, expires_at, revoked_at, created_at,
                       row_version, created_by_subject, create_reason,
                       revoked_by_subject, revoke_reason
                FROM bag.access_grants
                WHERE source_id=ANY($1::text[])
                ORDER BY created_at DESC, grant_id LIMIT $2
            """,
            limit=1000,
        )

    async def list_platform_role_bindings(
        self, ctx: AdminContext
    ) -> list[dict[str, Any]]:
        return await self._scoped_rows(
            ctx=ctx,
            roles=("PLATFORM_ADMIN", "AUDITOR"),
            global_sql="""
                SELECT binding_id, principal_kind, principal_id, role_name,
                       source_id, expires_at, revoked_at, row_version,
                       created_by_subject, created_by_client, reason,
                       created_at, updated_at
                FROM bag.platform_role_bindings
                ORDER BY created_at DESC, binding_id LIMIT $1
            """,
            scoped_sql="""
                SELECT binding_id, principal_kind, principal_id, role_name,
                       source_id, expires_at, revoked_at, row_version,
                       created_by_subject, created_by_client, reason,
                       created_at, updated_at
                FROM bag.platform_role_bindings
                WHERE source_id=ANY($1::text[])
                ORDER BY created_at DESC, binding_id LIMIT $2
            """,
            limit=1000,
        )

    async def resolve_principal(
        self, ctx: AdminContext, *, principal_kind: str, principal_id: str
    ) -> dict[str, Any]:
        if principal_kind not in {"subject", "group"}:
            raise AdminValidationError("principal kind must be subject or group")
        principal_id = principal_id.strip()
        if not principal_id or len(principal_id) > 512:
            raise AdminValidationError("principal id is required and must be <=512 characters")

        scope = ctx.source_scope("PLATFORM_ADMIN", "ACCESS_ADMIN", "AUDITOR")

        async def selected(sql):
            rows = await self.db.require_pool().fetch(
                sql, principal_kind, principal_id, None if scope is None else sorted(scope)
            )
            return [_json_record(row) for row in rows]

        grants = await selected("""SELECT * FROM bag.access_grants
            WHERE principal_kind=$1 AND principal_id=$2
              AND ($3::text[] IS NULL OR source_id=ANY($3))
            ORDER BY created_at DESC, grant_id LIMIT 101""")
        assignments = await selected("""SELECT * FROM bag.business_role_assignments
            WHERE principal_kind=$1 AND principal_id=$2
              AND ($3::text[] IS NULL OR source_id=ANY($3))
            ORDER BY created_at DESC, assignment_id LIMIT 101""")
        overrides = await selected("""SELECT * FROM bag.capability_overrides
            WHERE principal_kind=$1 AND principal_id=$2
              AND ($3::text[] IS NULL OR source_id=ANY($3))
            ORDER BY created_at DESC, override_id LIMIT 101""")
        platform_roles: list[dict[str, Any]] = []
        if ctx.has_role("PLATFORM_ADMIN", "AUDITOR"):
            role_scope = ctx.source_scope("PLATFORM_ADMIN", "AUDITOR")
            rows = await self.db.require_pool().fetch("""SELECT * FROM bag.platform_role_bindings
                WHERE principal_kind=$1 AND principal_id=$2
                  AND ($3::text[] IS NULL OR source_id=ANY($3))
                ORDER BY created_at DESC, binding_id LIMIT 101""",
                principal_kind, principal_id, None if role_scope is None else sorted(role_scope))
            platform_roles = [_json_record(row) for row in rows]
        return {
            "principal_kind": principal_kind,
            "principal_id": principal_id,
            "directory_status": "not_configured",
            "mode": "exact-id",
            "existence_verified": False,
            "truncated": any(len(items) > 100 for items in (grants, assignments, overrides, platform_roles)),
            "display_name": None,
            "platform_roles": platform_roles[:100],
            "grants": grants[:100],
            "business_role_assignments": assignments[:100],
            "capability_overrides": overrides[:100],
        }

    async def list_business_roles(self) -> list[dict[str, Any]]:
        rows = await self.db.require_pool().fetch(
            """
            SELECT r.role_id, r.display_name, r.description, r.built_in,
                   r.enabled, r.policy_version,
                   coalesce(
                     json_agg(c.capability_key ORDER BY c.capability_key)
                       FILTER (WHERE c.capability_key IS NOT NULL),
                     '[]'::json
                   ) AS capabilities
            FROM bag.business_roles r
            LEFT JOIN bag.business_role_capabilities c ON c.role_id=r.role_id
            GROUP BY r.role_id, r.display_name, r.description, r.built_in,
                     r.enabled, r.policy_version
            ORDER BY r.role_id
            """
        )
        return [_json_record(row) for row in rows]

    async def list_business_role_assignments(
        self, ctx: AdminContext
    ) -> list[dict[str, Any]]:
        return await self._scoped_rows(
            ctx=ctx,
            roles=("PLATFORM_ADMIN", "ACCESS_ADMIN", "AUDITOR"),
            global_sql="""
                SELECT assignment_id, principal_kind, principal_id, role_id,
                       source_id, company_id, expires_at, revoked_at,
                       row_version, created_by_subject, reason, created_at, updated_at
                FROM bag.business_role_assignments
                ORDER BY created_at DESC, assignment_id LIMIT $1
            """,
            scoped_sql="""
                SELECT assignment_id, principal_kind, principal_id, role_id,
                       source_id, company_id, expires_at, revoked_at,
                       row_version, created_by_subject, reason, created_at, updated_at
                FROM bag.business_role_assignments
                WHERE source_id=ANY($1::text[])
                ORDER BY created_at DESC, assignment_id LIMIT $2
            """,
            limit=1000,
        )

    async def list_capability_overrides(
        self, ctx: AdminContext
    ) -> list[dict[str, Any]]:
        return await self._scoped_rows(
            ctx=ctx,
            roles=("PLATFORM_ADMIN", "ACCESS_ADMIN", "AUDITOR"),
            global_sql="""
                SELECT override_id, principal_kind, principal_id, capability_key,
                       source_id, company_id, effect, expires_at, revoked_at,
                       row_version, created_by_subject, reason, created_at, updated_at
                FROM bag.capability_overrides
                ORDER BY created_at DESC, override_id LIMIT $1
            """,
            scoped_sql="""
                SELECT override_id, principal_kind, principal_id, capability_key,
                       source_id, company_id, effect, expires_at, revoked_at,
                       row_version, created_by_subject, reason, created_at, updated_at
                FROM bag.capability_overrides
                WHERE source_id=ANY($1::text[])
                ORDER BY created_at DESC, override_id LIMIT $2
            """,
            limit=1000,
        )

    async def list_company_scope_mappings(
        self, ctx: AdminContext
    ) -> list[dict[str, Any]]:
        return await self._scoped_rows(
            ctx=ctx,
            roles=("PLATFORM_ADMIN", "PROFILE_ADMIN", "AUDITOR"),
            global_sql="""
                SELECT m.scope_mapping_id, m.profile_id, p.source_id, p.company_id,
                       p.status AS profile_status, p.metadata_fingerprint,
                       m.entity_set, m.company_property, m.literal_kind,
                       m.created_by, m.created_at, m.updated_at
                FROM bag.company_scope_mappings m
                JOIN bag.semantic_profiles p ON p.profile_id=m.profile_id
                ORDER BY p.source_id, m.entity_set, m.scope_mapping_id LIMIT $1
            """,
            scoped_sql="""
                SELECT m.scope_mapping_id, m.profile_id, p.source_id, p.company_id,
                       p.status AS profile_status, p.metadata_fingerprint,
                       m.entity_set, m.company_property, m.literal_kind,
                       m.created_by, m.created_at, m.updated_at
                FROM bag.company_scope_mappings m
                JOIN bag.semantic_profiles p ON p.profile_id=m.profile_id
                WHERE p.source_id=ANY($1::text[])
                ORDER BY p.source_id, m.entity_set, m.scope_mapping_id LIMIT $2
            """,
            limit=1000,
        )

    async def list_profiles(self, ctx: AdminContext) -> list[dict[str, Any]]:
        return await self._scoped_rows(
            ctx=ctx,
            roles=("PLATFORM_ADMIN", "PROFILE_ADMIN", "AUDITOR"),
            global_sql="""
                SELECT profile_id, source_id, company_id, preset_id, profile_name,
                       profile_version, status, metadata_fingerprint,
                       capability_fingerprint, profile_fingerprint, created_by,
                       validated_by, created_at, validated_at, retired_at,
                       CASE WHEN validation_evidence_json IS NULL THEN NULL
                            WHEN validation_evidence_json ? 'machine_scope' THEN 'MACHINE'
                            ELSE 'NATIVE' END AS evidence_basis
                FROM bag.semantic_profiles
                ORDER BY source_id, company_id NULLS FIRST, profile_name,
                         profile_version DESC LIMIT $1
            """,
            scoped_sql="""
                SELECT profile_id, source_id, company_id, preset_id, profile_name,
                       profile_version, status, metadata_fingerprint,
                       capability_fingerprint, profile_fingerprint, created_by,
                       validated_by, created_at, validated_at, retired_at,
                       CASE WHEN validation_evidence_json IS NULL THEN NULL
                            WHEN validation_evidence_json ? 'machine_scope' THEN 'MACHINE'
                            ELSE 'NATIVE' END AS evidence_basis
                FROM bag.semantic_profiles
                WHERE source_id=ANY($1::text[])
                ORDER BY source_id, company_id NULLS FIRST, profile_name,
                         profile_version DESC LIMIT $2
            """,
            limit=1000,
        )

    async def list_access_audit(self, ctx: AdminContext) -> list[dict[str, Any]]:
        return await self._scoped_rows(
            ctx=ctx,
            roles=("PLATFORM_ADMIN", "AUDITOR"),
            global_sql="""
                SELECT event_id, occurred_at, request_id, principal_subject, client_id,
                       tool_name, source_id, company_id, outcome, returned_items,
                       duration_ms, detail_code, adapter_kind, adapter_version,
                       upstream_sha, policy_version, metadata_fingerprint,
                       response_bytes, truncated
                FROM bag.audit_events ORDER BY occurred_at DESC, event_id LIMIT $1
            """,
            scoped_sql="""
                SELECT event_id, occurred_at, request_id, principal_subject, client_id,
                       tool_name, source_id, company_id, outcome, returned_items,
                       duration_ms, detail_code, adapter_kind, adapter_version,
                       upstream_sha, policy_version, metadata_fingerprint,
                       response_bytes, truncated
                FROM bag.audit_events
                WHERE source_id=ANY($1::text[])
                ORDER BY occurred_at DESC, event_id LIMIT $2
            """,
            limit=500,
        )

    async def list_admin_audit(self, ctx: AdminContext) -> list[dict[str, Any]]:
        return await self._scoped_rows(
            ctx=ctx,
            roles=("PLATFORM_ADMIN", "AUDITOR"),
            global_sql="""
                SELECT event_id, occurred_at, request_id, actor_subject, actor_client_id,
                       action, target_type, target_id, source_id, company_id, reason,
                       idempotency_key, policy_version, before_fingerprint,
                       after_fingerprint, safe_change_json, outcome, detail_code
                FROM bag.admin_audit_events
                ORDER BY occurred_at DESC, event_id LIMIT $1
            """,
            scoped_sql="""
                SELECT event_id, occurred_at, request_id, actor_subject, actor_client_id,
                       action, target_type, target_id, source_id, company_id, reason,
                       idempotency_key, policy_version, before_fingerprint,
                       after_fingerprint, safe_change_json, outcome, detail_code
                FROM bag.admin_audit_events
                WHERE source_id=ANY($1::text[])
                ORDER BY occurred_at DESC, event_id LIMIT $2
            """,
            limit=500,
        )

    async def overview(self, ctx: AdminContext) -> dict[str, int]:
        scope = ctx.source_scope()
        if ctx.selected_source:
            scope = {ctx.selected_source} if scope is None or ctx.selected_source in scope else set()
        row = await self.db.require_pool().fetchrow("""
            SELECT (SELECT count(*) FROM bag.sources WHERE $1::text[] IS NULL OR source_id=ANY($1)) AS sources,
                   (SELECT count(*) FROM bag.companies WHERE $1::text[] IS NULL OR source_id=ANY($1)) AS companies,
                   (SELECT count(*) FROM bag.source_capabilities WHERE drift_status='DRIFTED'
                      AND ($1::text[] IS NULL OR source_id=ANY($1))) AS drifted_sources
        """, None if scope is None else sorted(scope))
        return dict(row)


class AdminAPI:
    def __init__(self, settings: Settings, runtime):
        self.settings = settings
        self.runtime = runtime
        read_db = runtime.admin_db or runtime.db
        self.repository = AdminRepository(read_db)
        self.mutations = (
            AdminMutationService(
                runtime.admin_db,
                production=settings.environment == "production",
            )
            if settings.admin_mutations_enabled and runtime.admin_db is not None
            else None
        )
        self.probe = AdminSourceProbe(
            runtime,
            SourceEgressPolicy(
                allowed_hosts=settings.admin_source_allowed_hosts,
                allowed_cidrs=settings.admin_source_allowed_cidrs,
            ),
        )
        self.verifier = JWTTokenVerifier(
            settings,
            audience=settings.admin_oauth_audience,
            required_scope=settings.admin_oauth_required_scope,
            resource=settings.admin_oauth_audience,
        )
        self.sessions = (
            AdminSessionManager(settings, runtime.redis, self.verifier)
            if settings.admin_ui_enabled
            else None
        )
        if self.sessions is not None:
            self.sessions.audit_hook = self._audit_session_event
        self._denial_window_start = 0.0
        self._denial_window_count = 0

    async def _audit_session_event(self, event: str, subject: str, client_id: str, request: Request):
        """Login/logout evidence (A01). Subject/client come from the verified session only."""
        if self.mutations is None:
            return
        await self.mutations.record_admin_event(
            actor=AdminActor(subject=subject, client_id=client_id), action=event,
            target_type="admin_session", target_id=None, source_id=None, company_id=None,
            reason="interactive admin session " + event.rsplit(".", 1)[-1],
            request_id=_request_id(request), outcome="success",
        )

    _DENIAL_WINDOW_SECONDS = 60.0
    _DENIAL_WINDOW_MAX = 30

    @staticmethod
    def _looks_like_jwt(raw: str) -> bool:
        parts = raw.split(".")
        return (
            len(parts) == 3 and len(raw) <= 8192
            and all(part and all(c.isalnum() or c in "-_=" for c in part) for part in parts)
        )

    async def _audit_rejected_bearer(self, request: Request, raw_token: str) -> None:
        """Audit a rejected bearer credential (A03/A04) without letting anonymous callers flood.

        Only a syntactically valid JWT-shaped credential is recorded (random garbage and
        scanners leave no row), at most _DENIAL_WINDOW_MAX rows per minute per process. The
        row never contains token material or unverified claims: the actor is "unverified".
        """
        if self.mutations is None or not self._looks_like_jwt(raw_token):
            return
        now = time.monotonic()
        if now - self._denial_window_start >= self._DENIAL_WINDOW_SECONDS:
            self._denial_window_start, self._denial_window_count = now, 0
        if self._denial_window_count >= self._DENIAL_WINDOW_MAX:
            return
        self._denial_window_count += 1
        try:
            await self.mutations.record_admin_event(
                actor=AdminActor(subject="unverified", client_id="unknown"),
                action="auth.denied", target_type="admin_route", target_id=None,
                source_id=None, company_id=None, reason="bearer credential rejected",
                request_id=_request_id(request), outcome="denied",
                detail_code="TOKEN_REJECTED",
                safe_change={"credential": "bearer", "path": request.url.path[:200]},
            )
        except Exception:  # noqa: BLE001 - the 401 stays authoritative if audit is down
            logging.getLogger("uvicorn.error").warning("admin denial audit write failed")

    @staticmethod
    def _groups(token: AccessToken) -> frozenset[str]:
        return claim_groups(token.claims or {})

    async def authenticate(self, request: Request) -> AdminContext | JSONResponse:
        header = request.headers.get("authorization", "")
        scheme, _, raw_token = header.partition(" ")
        session_id = None
        csrf_token = None

        if scheme.lower() == "bearer" and raw_token.strip():
            token = await self.verifier.verify_token(raw_token.strip())
            if token is None:
                await self._audit_rejected_bearer(request, raw_token.strip())
        elif self.sessions is not None:
            session = await self.sessions.resolve(request)
            if session is None:
                return JSONResponse({"error": "AUTH_REQUIRED"}, status_code=401)
            token = await self.sessions.verifier.verify_token(session.access_token)
            session_id = session.session_id
            csrf_token = session.csrf_token
        else:
            return JSONResponse({"error": "AUTH_REQUIRED"}, status_code=401)

        if token is None:
            return JSONResponse({"error": "AUTH_REQUIRED"}, status_code=401)
        request.state.admin_token = token

        await self.runtime.start()
        try:
            await self.runtime.rate_limit.check(
                subject=token.subject or "",
                source_id="__admin__",
                tool="admin_api",
            )
        except RateLimitExceeded:
            return JSONResponse({"error": "RATE_LIMITED"}, status_code=429)
        except Exception:  # noqa: BLE001 - admin API fails closed on limiter dependency loss
            return JSONResponse({"error": "ADMIN_DEPENDENCY_UNAVAILABLE"}, status_code=503)

        try:
            groups = self._groups(token)
        except PermissionError:
            return JSONResponse({"error": "PLATFORM_ROLE_DENIED"}, status_code=403)
        bindings = await self.repository.resolve_bindings(token.subject or "", groups)
        if not bindings:
            return JSONResponse({"error": "PLATFORM_ROLE_DENIED"}, status_code=403)
        try:
            page_limit = int(request.query_params.get("limit", "50"))
            page_offset = int(request.query_params.get("offset", "0"))
            if not 1 <= page_limit <= 200 or not 0 <= page_offset <= 100_000:
                raise ValueError("invalid pagination")
        except ValueError:
            return JSONResponse({"error": "INVALID_REQUEST"}, status_code=400)
        ctx = AdminContext(
            token=token,
            groups=groups,
            bindings=bindings,
            session_id=session_id,
            csrf_token=csrf_token,
            page_limit=page_limit, page_offset=page_offset,
            selected_source=request.query_params.get("source_id") or None,
        )
        request.state.admin_context = ctx
        return ctx

    async def serve(self, request: Request, handler):
        try:
            guard = await self.csrf_guard(request) if request.method in {"POST", "PUT", "PATCH", "DELETE"} else None
            response = guard if guard is not None else await handler(request)
            ctx = getattr(request.state, "admin_context", None)
            if ctx is not None and isinstance(response, JSONResponse) and response.status_code == 200:
                payload = json.loads(response.body)
                if isinstance(payload, dict) and "access" in payload and "admin" in payload:
                    more = any(len(payload[key]) > ctx.page_limit for key in ("access", "admin"))
                    for key in ("access", "admin"):
                        payload[key] = payload[key][:ctx.page_limit]
                    payload.update(limit=ctx.page_limit, offset=ctx.page_offset,
                                   next_offset=ctx.page_offset + ctx.page_limit if more else None)
                    response = JSONResponse(payload)
                if isinstance(payload, dict) and isinstance(payload.get("items"), list) and "next_offset" not in payload:
                    items = payload["items"]
                    payload.update(items=items[:ctx.page_limit], limit=ctx.page_limit, offset=ctx.page_offset,
                                   next_offset=ctx.page_offset + ctx.page_limit if len(items) > ctx.page_limit else None)
                    response = JSONResponse(payload)
            actor_token = ctx.token if ctx is not None else getattr(request.state, "admin_token", None)
            if response.status_code == 403 and actor_token is not None and self.mutations is not None:
                await self.mutations.record_admin_event(
                    actor=AdminActor(subject=actor_token.subject or "", client_id=actor_token.client_id), action=f"admin.{handler.__name__}",
                    target_type="admin_route", target_id=None, source_id=None, company_id=None,
                    reason="server authorization denied", request_id=_request_id(request), outcome="denied",
                    detail_code="ADMIN_REQUEST_DENIED",
                )
        except Exception:  # noqa: BLE001 - safe dependency boundary, including read handlers
            response = JSONResponse({"error": "ADMIN_DEPENDENCY_UNAVAILABLE"}, status_code=503)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        logging.getLogger("uvicorn.error").info(
            "admin_request action=%s status=%s request_id=%s actor=%s",
            handler.__name__, response.status_code, _request_id(request),
            getattr(getattr(request.state, "admin_token", None), "subject", "anonymous"),
        )
        return response

    async def csrf_guard(self, request: Request, *, allow_bearer=True):
        if self.sessions is None:
            return None
        scheme, _, bearer = request.headers.get("authorization", "").partition(" ")
        if allow_bearer and scheme.lower() == "bearer" and bearer.strip():
            return None
        if not request.cookies.get(self.sessions.SESSION_COOKIE):
            return None
        session = await self.sessions.resolve(request)
        if session is None:
            return JSONResponse({"error": "AUTH_REQUIRED"}, status_code=401)
        supplied = request.headers.get("x-csrf-token", "")
        if not supplied or not secrets.compare_digest(supplied.encode(), session.csrf_token.encode()):
            token = await self.sessions.verifier.verify_token(session.access_token)
            if token is not None:
                request.state.admin_token = token
            return JSONResponse({"error": "CSRF_DENIED"}, status_code=403)
        return None

    @staticmethod
    def _denied() -> JSONResponse:
        return JSONResponse({"error": "PLATFORM_ROLE_DENIED"}, status_code=403)

    @staticmethod
    def _disabled() -> JSONResponse:
        return JSONResponse({"error": "ADMIN_MUTATIONS_DISABLED"}, status_code=503)

    @staticmethod
    def _mutation_error(exc: Exception) -> JSONResponse:
        if isinstance(exc, AdminConflict):
            status_code = 409
        elif isinstance(exc, AdminNotFound):
            status_code = 404
        elif isinstance(exc, (AdminValidationError, ValueError, TypeError)):
            status_code = 400
        elif isinstance(exc, SourceEgressDenied):
            status_code = 403
        elif isinstance(exc, CapabilityUnsupported):
            # A domain refusal (no positive capability evidence), not a server fault.
            status_code = 409
        elif isinstance(exc, CapabilityObserverUnavailable):
            # Same split as the MCP tool path: only a transient observer failure invites a retry.
            if getattr(exc, "transient", False) is True:
                return JSONResponse({"error": "CAPABILITY_OBSERVER_UNAVAILABLE"}, status_code=503)
            return JSONResponse({"error": "CAPABILITY_OBSERVER_REJECTED"}, status_code=502)
        else:
            status_code = 500
        code = getattr(exc, "code", None)
        if not isinstance(code, str):
            code = "INVALID_REQUEST" if status_code == 400 else "ADMIN_DEPENDENCY_FAILED"
        return JSONResponse({"error": code}, status_code=status_code)

    @staticmethod
    def _actor(ctx: AdminContext) -> AdminActor:
        return AdminActor(
            subject=ctx.token.subject or "",
            client_id=ctx.token.client_id,
        )

    def _step_up_guard(self, ctx: AdminContext):
        approved = {value.strip() for value in self.settings.admin_step_up_acr_values.split(",") if value.strip()}
        claims = ctx.token.claims or {}
        auth_time = claims.get("auth_time")
        if (
            not approved
            or not isinstance(claims.get("acr"), str)
            or claims.get("acr") not in approved
            or not isinstance(auth_time, int)
            or isinstance(auth_time, bool)
            or not 0 <= time.time() - auth_time <= 300
        ):
            return JSONResponse({"error": "STEP_UP_REQUIRED"}, status_code=403)
        return None

    async def admin_root(self, _request: Request):
        return RedirectResponse("/admin/", status_code=302)

    async def admin_ui(self, _request: Request):
        static_path = Path(__file__).resolve().parent / "static" / "admin.html"
        return FileResponse(
            static_path,
            media_type="text/html",
            headers={
                "Cache-Control": "no-store",
                "Content-Security-Policy": (
                    "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                    "script-src 'self'; img-src 'self' data:; "
                    "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
                    "form-action 'self'"
                ),
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
                "X-Frame-Options": "DENY",
            },
        )

    async def admin_js(self, _request: Request):
        static_path = Path(__file__).resolve().parent / "static" / "admin.js"
        return FileResponse(
            static_path,
            media_type="text/javascript",
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    async def login(self, request: Request):
        if self.sessions is None:
            return JSONResponse({"error": "ADMIN_UI_DISABLED"}, status_code=404)
        try:
            return await self.sessions.login(request)
        except Exception:  # noqa: BLE001 - redact OIDC/session dependency failures
            return JSONResponse({"error": "OIDC_LOGIN_UNAVAILABLE"}, status_code=503)

    async def callback(self, request: Request):
        if self.sessions is None:
            return JSONResponse({"error": "ADMIN_UI_DISABLED"}, status_code=404)
        try:
            async with asyncio.timeout(30):
                return await self.sessions.callback(request)
        except Exception:  # noqa: BLE001 - never expose token-exchange internals
            return JSONResponse({"error": "OIDC_LOGIN_FAILED"}, status_code=401)

    async def logout(self, request: Request):
        if self.sessions is None:
            return JSONResponse({"error": "ADMIN_UI_DISABLED"}, status_code=404)
        guard = await self.csrf_guard(request, allow_bearer=False)
        if guard is not None:
            return guard
        return await self.sessions.logout(request)

    async def me(self, request: Request):
        ctx = await self.authenticate(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        return JSONResponse(
            {
                "subject": ctx.token.subject,
                "client_id": ctx.token.client_id,
                "groups": sorted(ctx.groups),
                "roles": [
                    {"role": binding.role_name, "source_id": binding.source_id}
                    for binding in ctx.bindings
                ],
                "mutations_enabled": self.mutations is not None,
                "csrf_token": ctx.csrf_token,
                "session_authenticated": ctx.session_id is not None,
                "business_capability_enforcement_enabled": self.settings.business_capability_enforcement_enabled,
                "platform_role_step_up_configured": bool(self.settings.admin_step_up_acr_values.strip()),
            }
        )

    async def overview_view(self, request: Request):
        ctx = await self.authenticate(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        return JSONResponse(await self.repository.overview(ctx))

    async def sources(self, request: Request):
        ctx = await self.authenticate(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        return JSONResponse({"items": await self.repository.list_sources(ctx)})

    async def companies(self, request: Request):
        ctx = await self.authenticate(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        return JSONResponse({"items": await self.repository.list_companies(ctx)})

    async def _intake_scope_allowed(self, ctx: AdminContext, source_id: str, company_id: UUID) -> bool:
        """Require source-scoped admin authority and the actor's current business allow grant."""
        if (not source_id or len(source_id) > 128
                or any(not (char.isascii() and (char.isalnum() or char in "._-")) for char in source_id)):
            return False
        subject = ctx.token.subject
        if not isinstance(subject, str) or not subject:
            return False
        row = await self.repository.db.require_pool().fetchrow(
            """
            SELECT c.enabled AND s.enabled AS active,
                   EXISTS (
                     SELECT 1 FROM bag.platform_role_bindings b
                     WHERE b.revoked_at IS NULL
                       AND (b.expires_at IS NULL OR b.expires_at>now())
                       AND (b.source_id IS NULL OR b.source_id=s.source_id)
                       AND b.role_name=ANY($5::text[])
                       AND ((b.principal_kind='subject' AND b.principal_id=$3)
                         OR (b.principal_kind='group' AND b.principal_id=ANY($4::text[])))
                   ) AS has_admin_role,
                   EXISTS (
                     SELECT 1 FROM bag.access_grants a
                     WHERE a.effect='allow' AND a.revoked_at IS NULL
                       AND (a.expires_at IS NULL OR a.expires_at>now())
                       AND (a.source_id=s.source_id OR a.all_sources)
                       AND (a.company_id IS NULL OR a.company_id=c.company_id)
                       AND ((a.principal_kind='subject' AND a.principal_id=$3)
                         OR (a.principal_kind='group' AND a.principal_id=ANY($4::text[])))
                   ) AS has_allow,
                   EXISTS (
                     SELECT 1 FROM bag.access_grants a
                     WHERE a.effect='deny' AND a.revoked_at IS NULL
                       AND (a.expires_at IS NULL OR a.expires_at>now())
                       AND (a.source_id=s.source_id OR a.all_sources)
                       AND (a.company_id IS NULL OR a.company_id=c.company_id)
                       AND ((a.principal_kind='subject' AND a.principal_id=$3)
                         OR (a.principal_kind='group' AND a.principal_id=ANY($4::text[])))
                   ) AS has_deny
            FROM bag.companies c JOIN bag.sources s ON s.source_id=c.source_id
            WHERE c.company_id=$1 AND c.source_id=$2
            """,
            company_id, source_id, subject, sorted(ctx.groups),
            ["PLATFORM_ADMIN", "SOURCE_ADMIN", "ACCESS_ADMIN", "AUDITOR"],
        )
        return bool(
            row and row["active"] and row["has_admin_role"]
            and row["has_allow"] and not row["has_deny"]
        )

    async def intake_preview(self, request: Request):
        ctx = await self.authenticate(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        source_id = request.query_params.get("source_id", "")
        raw_company_id = request.query_params.get("company_id", "")
        try:
            company_id = UUID(raw_company_id)
            source_format = UploadFormat(request.query_params.get("format", ""))
        except (ValueError, TypeError):
            return JSONResponse({"error": "INVALID_REQUEST"}, status_code=400)
        if source_format not in {UploadFormat.XLSX, UploadFormat.CSV, UploadFormat.PDF, UploadFormat.IMAGE}:
            return JSONResponse({"error": "INVALID_REQUEST"}, status_code=400)
        try:
            if not await self._intake_scope_allowed(ctx, source_id, company_id):
                return JSONResponse({"error": "INTAKE_SCOPE_DENIED"}, status_code=403)
            content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if content_type not in {"", "application/octet-stream"}:
                return JSONResponse({"error": "INVALID_REQUEST"}, status_code=415)
            body = await _bounded_body(request, _INTAKE_MAX_BODY_BYTES)
            if not body:
                return JSONResponse({"error": "INVALID_REQUEST"}, status_code=400)
            result = await asyncio.to_thread(extract_upload, body, source_format, limits=_INTAKE_LIMITS)
            # Do not disclose parsed values if access was revoked while parsing.
            if not await self._intake_scope_allowed(ctx, source_id, company_id):
                return JSONResponse({"error": "INTAKE_SCOPE_DENIED"}, status_code=403)
            return JSONResponse(_intake_result(result))
        except Exception as exc:  # noqa: BLE001 - no parser or database detail crosses the boundary
            return self._mutation_error(exc)

    async def intake_manual_preview(self, request: Request):
        ctx = await self.authenticate(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        source_id = request.query_params.get("source_id", "")
        try:
            company_id = UUID(request.query_params.get("company_id", ""))
        except (ValueError, TypeError):
            return JSONResponse({"error": "INVALID_REQUEST"}, status_code=400)
        try:
            if not await self._intake_scope_allowed(ctx, source_id, company_id):
                return JSONResponse({"error": "INTAKE_SCOPE_DENIED"}, status_code=403)
            body = await _bounded_body(request, 256_000)
            try:
                payload = json.loads(body)
            except (UnicodeDecodeError, json.JSONDecodeError):
                return JSONResponse({"error": "INVALID_REQUEST"}, status_code=400)
            if not isinstance(payload, dict) or set(payload) != {"fields"} or not isinstance(payload["fields"], list):
                return JSONResponse({"error": "INVALID_REQUEST"}, status_code=400)
            fields = payload["fields"]
            if len(fields) > 500 or any(
                not isinstance(item, dict) or set(item) != {"key", "value"}
                or not isinstance(item["key"], str) or not isinstance(item["value"], str)
                for item in fields
            ):
                return JSONResponse({"error": "INVALID_REQUEST"}, status_code=400)
            result = await asyncio.to_thread(
                extract_manual_fields, tuple((item["key"], item["value"]) for item in fields)
            )
            if not await self._intake_scope_allowed(ctx, source_id, company_id):
                return JSONResponse({"error": "INTAKE_SCOPE_DENIED"}, status_code=403)
            return JSONResponse(_intake_result(result))
        except Exception as exc:  # noqa: BLE001 - no submitted values in logs or boundary errors
            return self._mutation_error(exc)

    async def capabilities(self, request: Request):
        ctx = await self.authenticate(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        return JSONResponse({"items": await self.repository.list_capabilities(ctx)})

    async def grants(self, request: Request):
        ctx = await self.authenticate(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        if not ctx.has_role("PLATFORM_ADMIN", "ACCESS_ADMIN", "AUDITOR"):
            return self._denied()
        return JSONResponse({"items": await self.repository.list_grants(ctx)})

    async def platform_role_bindings(self, request: Request):
        ctx = await self.authenticate(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        if not ctx.has_role("PLATFORM_ADMIN", "AUDITOR"):
            return self._denied()
        return JSONResponse(
            {"items": await self.repository.list_platform_role_bindings(ctx)}
        )

    async def principal_resolve(self, request: Request):
        ctx = await self.authenticate(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        if not ctx.has_role("PLATFORM_ADMIN", "ACCESS_ADMIN", "AUDITOR"):
            return self._denied()
        try:
            result = await self.repository.resolve_principal(
                ctx,
                principal_kind=request.query_params.get("kind", ""),
                principal_id=request.query_params.get("id", ""),
            )
            return JSONResponse(result)
        except Exception as exc:  # noqa: BLE001 - redact API boundary failures
            return self._mutation_error(exc)

    async def effective_access(self, request: Request):
        ctx = await self.authenticate(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        source_id = request.query_params.get("source_id", "")
        if not ctx.can_admin_source(source_id, "PLATFORM_ADMIN", "ACCESS_ADMIN", "AUDITOR"):
            return self._denied()
        try:
            return JSONResponse(await explain_access(
                self.repository.db.require_pool(), ctx=ctx,
                kind=request.query_params.get("kind", ""),
                principal_id=request.query_params.get("id", "").strip(),
                source_id=source_id, entity_set=request.query_params.get("entity_set", ""),
                limit=int(request.query_params.get("limit", "50")),
                offset=int(request.query_params.get("offset", "0")),
                effect=request.query_params.get("effect", ""),
                inheritance=request.query_params.get("inheritance", ""),
            ))
        except Exception as exc:  # noqa: BLE001 - redact boundary failures
            return self._mutation_error(exc)

    async def business_roles(self, request: Request):
        ctx = await self.authenticate(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        return JSONResponse({"items": await self.repository.list_business_roles()})

    async def business_role_assignments(self, request: Request):
        ctx = await self.authenticate(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        if not ctx.has_role("PLATFORM_ADMIN", "ACCESS_ADMIN", "AUDITOR"):
            return self._denied()
        return JSONResponse(
            {"items": await self.repository.list_business_role_assignments(ctx)}
        )

    async def capability_overrides(self, request: Request):
        ctx = await self.authenticate(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        if not ctx.has_role("PLATFORM_ADMIN", "ACCESS_ADMIN", "AUDITOR"):
            return self._denied()
        return JSONResponse(
            {"items": await self.repository.list_capability_overrides(ctx)}
        )

    async def company_scope_mappings(self, request: Request):
        ctx = await self.authenticate(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        if not ctx.has_role("PLATFORM_ADMIN", "PROFILE_ADMIN", "AUDITOR"):
            return self._denied()
        return JSONResponse(
            {"items": await self.repository.list_company_scope_mappings(ctx)}
        )

    async def profiles(self, request: Request):
        ctx = await self.authenticate(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        if not ctx.has_role("PLATFORM_ADMIN", "PROFILE_ADMIN", "AUDITOR"):
            return self._denied()
        return JSONResponse({"items": await self.repository.list_profiles(ctx)})

    async def profile_detail(self, request: Request):
        ctx = await self.authenticate(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        if not ctx.has_role("PLATFORM_ADMIN", "PROFILE_ADMIN", "AUDITOR"):
            return self._denied()
        try:
            profile_id = UUID(request.path_params["profile_id"])
            pool = self.repository.db.require_pool()
            row = await pool.fetchrow("""SELECT profile_id, source_id, company_id, profile_name,
                profile_version, status, metadata_fingerprint, profile_fingerprint,
                validation_evidence_json, profile_json FROM bag.semantic_profiles WHERE profile_id=$1""", profile_id)
            if row is None or not ctx.can_admin_source(row["source_id"], "PLATFORM_ADMIN", "PROFILE_ADMIN", "AUDITOR"):
                return JSONResponse({"error": "NOT_FOUND"}, status_code=404)
            mappings = await pool.fetch("""SELECT canonical_concept, mapping_status, confidence, mapping_json,
                evidence_json FROM bag.semantic_mappings WHERE profile_id=$1 ORDER BY canonical_concept LIMIT 200""", profile_id)
            return JSONResponse({**_json_record(row), "mappings": [_json_record(item) for item in mappings]})
        except Exception as exc:  # noqa: BLE001 - safe API boundary
            return self._mutation_error(exc)

    async def audit(self, request: Request):
        ctx = await self.authenticate(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        if not ctx.has_role("PLATFORM_ADMIN", "AUDITOR"):
            return self._denied()
        result = {"access": await self.repository.list_access_audit(ctx)}
        if self.runtime.admin_db is not None:
            result["admin"] = await self.repository.list_admin_audit(ctx)
        else:
            result["admin"] = []
        return JSONResponse(result)

    async def source_detail_view(self, request: Request):
        ctx = await self.authenticate(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        item = await self.repository.source_detail(ctx, request.path_params["source_id"])
        if item is None:
            return JSONResponse({"error": "SOURCE_NOT_FOUND"}, status_code=404)
        return JSONResponse(item)

    async def company_detail_view(self, request: Request):
        ctx = await self.authenticate(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        try:
            company_id = UUID(request.path_params["company_id"])
        except ValueError:
            return JSONResponse({"error": "COMPANY_NOT_FOUND"}, status_code=404)
        item = await self.repository.company_detail(ctx, company_id)
        if item is None:
            return JSONResponse({"error": "COMPANY_NOT_FOUND"}, status_code=404)
        return JSONResponse(item)

    async def company_changes(self, request: Request):
        ctx = await self.authenticate(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        reader = self.runtime.change_ledger_reader
        if reader is None:
            return JSONResponse({"error": "LEDGER_NOT_CONFIGURED"}, status_code=503)
        try:
            company_id = UUID(request.path_params["company_id"])
        except (ValueError, TypeError):
            return JSONResponse({"error": "COMPANY_NOT_FOUND"}, status_code=404)
        try:
            limit_text = request.query_params.get("limit", "50")
            offset_text = request.query_params.get("offset", "0")
            if (not re.fullmatch(r"[0-9]{1,3}", limit_text)
                    or not re.fullmatch(r"[0-9]{1,5}", offset_text)):
                raise ValueError
            limit = int(limit_text)
            offset = int(offset_text)
        except (ValueError, TypeError):
            return JSONResponse({"error": "INVALID_PAGINATION"}, status_code=400)
        if not 1 <= limit <= 100 or not 0 <= offset <= 10_000:
            return JSONResponse({"error": "INVALID_PAGINATION"}, status_code=400)
        try:
            scope = await self.repository.ledger_scope_for_company(ctx, company_id)
        except Exception:  # noqa: BLE001 - fail closed without exposing database errors
            return JSONResponse({"error": "LEDGER_SCOPE_UNAVAILABLE"}, status_code=503)
        if scope is None:
            return JSONResponse({"error": "COMPANY_NOT_FOUND"}, status_code=404)

        try:
            items = await reader.list_inflight(Scope(*scope), limit=limit, offset=offset)
        except Exception:  # noqa: BLE001 - the ledger failure details are not a public API
            return JSONResponse({"error": "LEDGER_READ_UNAVAILABLE"}, status_code=503)
        try:
            scope_after = await self.repository.ledger_scope_for_company(ctx, company_id)
        except Exception:  # noqa: BLE001 - fail closed without exposing database errors
            return JSONResponse({"error": "LEDGER_SCOPE_UNAVAILABLE"}, status_code=503)
        if scope_after != scope:
            return JSONResponse({"error": "COMPANY_NOT_FOUND"}, status_code=404)
        return JSONResponse({"items": items})

    async def company_change_status(self, request: Request):
        ctx = await self.authenticate(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        reader = self.runtime.change_ledger_reader
        if reader is None:
            return JSONResponse({"error": "LEDGER_NOT_CONFIGURED"}, status_code=503)
        try:
            company_id = UUID(request.path_params["company_id"])
            change_id = UUID(request.path_params["change_id"])
        except (ValueError, TypeError):
            return JSONResponse({"error": "CHANGE_NOT_FOUND"}, status_code=404)
        try:
            scope = await self.repository.ledger_scope_for_company(ctx, company_id)
        except Exception:  # noqa: BLE001 - fail closed without exposing database errors
            return JSONResponse({"error": "LEDGER_SCOPE_UNAVAILABLE"}, status_code=503)
        if scope is None:
            return JSONResponse({"error": "CHANGE_NOT_FOUND"}, status_code=404)

        try:
            status = await reader.operator_status(Scope(*scope), change_id)
        except LedgerError as exc:
            if exc.code == "CHANGE_NOT_FOUND":
                return JSONResponse({"error": "CHANGE_NOT_FOUND"}, status_code=404)
            return JSONResponse({"error": "LEDGER_READ_UNAVAILABLE"}, status_code=503)
        except Exception:  # noqa: BLE001 - the ledger failure details are not a public API
            return JSONResponse({"error": "LEDGER_READ_UNAVAILABLE"}, status_code=503)
        if type(status) is not dict:
            return JSONResponse({"error": "LEDGER_READ_UNAVAILABLE"}, status_code=503)
        try:
            scope_after = await self.repository.ledger_scope_for_company(ctx, company_id)
        except Exception:  # noqa: BLE001 - fail closed without exposing database errors
            return JSONResponse({"error": "LEDGER_SCOPE_UNAVAILABLE"}, status_code=503)
        if scope_after != scope:
            return JSONResponse({"error": "CHANGE_NOT_FOUND"}, status_code=404)
        visible_fields = {
            "change_id", "kind", "lifecycle", "authorization", "execution", "verification",
            "call_ownership", "reservation", "dispatch", "claim_generation", "expires_at",
            "created_at", "updated_at",
        }
        return JSONResponse({key: status[key] for key in visible_fields if key in status})

    async def source_update(self, request: Request):
        ctx = await self.authenticate(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        if self.mutations is None:
            return self._disabled()
        source_id = request.path_params["source_id"]
        if not ctx.can_admin_source(source_id, "PLATFORM_ADMIN", "SOURCE_ADMIN"):
            return self._denied()
        try:
            body = await _json_body(request)
            if str(body.get("source_id", source_id)) != source_id:
                raise AdminValidationError("source_id is immutable")
            if ctx.source_scope("PLATFORM_ADMIN", "SOURCE_ADMIN") is not None:
                current = await self.repository.source_detail(ctx, source_id)
                if current is None:
                    return JSONResponse({"error": "SOURCE_NOT_FOUND"}, status_code=404)
                # Repointing a delegated source to another approved base/credential can
                # otherwise turn an A-only administrator into a confused deputy for B.
                if any(str(body.get(key, "")) != str(current.get(key) or "") for key in (
                    "base_url", "username_secret_ref", "password_secret_ref"
                )):
                    return self._denied()
            async def preflight():
                if _boolean(body, "enabled", True):
                    await self.probe.probe(
                        base_url=str(body.get("base_url", "")),
                        username_secret_ref=str(body.get("username_secret_ref", "")),
                        password_secret_ref=str(body.get("password_secret_ref", "")),
                        display_name=str(body.get("display_name", "")),
                        platform_version_hint=body.get("platform_version_hint"),
                    )
            result = await self.mutations.update_source(
                actor=self._actor(ctx),
                source_id=source_id,
                expected_version=int(body.get("expected_version", 0)),
                display_name=str(body.get("display_name", "")),
                base_url=str(body.get("base_url", "")),
                username_secret_ref=str(body.get("username_secret_ref", "")),
                password_secret_ref=str(body.get("password_secret_ref", "")),
                tags=[str(item) for item in body.get("tags", [])],
                enabled=_boolean(body, "enabled", True),
                preflight=preflight,
                reason=str(body.get("reason", "")),
                request_id=_request_id(request),
                idempotency_key=request.headers.get("idempotency-key", ""),
            )
            return JSONResponse(result)
        except Exception as exc:  # noqa: BLE001 - redact API boundary failures
            return self._mutation_error(exc)

    async def source_tenant_bind(self, request: Request):
        ctx = await self.authenticate(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        if self.mutations is None:
            return self._disabled()
        # Tenant assignment changes the boundary used for cross-service ledger reads.
        # Only an unscoped platform administrator with recent step-up may set it.
        if ctx.source_scope("PLATFORM_ADMIN") is not None:
            return self._denied()
        guard = self._step_up_guard(ctx)
        if guard is not None:
            return guard
        try:
            source_id = request.path_params["source_id"]
            body = await _json_body(request)
            result = await self.mutations.bind_source_tenant(
                actor=self._actor(ctx),
                source_id=source_id,
                tenant_id=body.get("tenant_id"),
                expected_version=body.get("expected_version"),
                reason=str(body.get("reason", "")),
                request_id=_request_id(request),
                idempotency_key=request.headers.get("idempotency-key", ""),
            )
            return JSONResponse(result)
        except Exception as exc:  # noqa: BLE001 - redact API boundary failures
            return self._mutation_error(exc)

    async def company_ledger_binding(self, request: Request):
        ctx = await self.authenticate(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        if self.mutations is None:
            return self._disabled()
        # The cross-service company key is a global scope boundary and is bound
        # only by an unscoped platform administrator after recent step-up.
        if ctx.source_scope("PLATFORM_ADMIN") is not None:
            return self._denied()
        guard = self._step_up_guard(ctx)
        if guard is not None:
            return guard
        try:
            company_id = UUID(request.path_params["company_id"])
            body = await _json_body(request)
            result = await self.mutations.bind_company_ledger_identity(
                actor=self._actor(ctx),
                company_id=company_id,
                ledger_company_id=body.get("ledger_company_id"),
                expected_version=body.get("expected_version"),
                reason=str(body.get("reason", "")),
                request_id=_request_id(request),
                idempotency_key=request.headers.get("idempotency-key", ""),
            )
            return JSONResponse(result)
        except Exception as exc:  # noqa: BLE001 - redact API boundary failures
            return self._mutation_error(exc)

    async def company_update(self, request: Request):
        ctx = await self.authenticate(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        if self.mutations is None:
            return self._disabled()
        try:
            company_id = UUID(request.path_params["company_id"])
            current = await self.repository.company_detail(ctx, company_id)
            if current is None:
                return self._denied()
            if not ctx.can_admin_source(
                current["source_id"], "PLATFORM_ADMIN", "SOURCE_ADMIN"
            ):
                return self._denied()
            body = await _json_body(request)
            if "source_id" in body and body["source_id"] != current["source_id"]:
                raise AdminValidationError("company source_id is immutable")
            if "external_ref" in body and body["external_ref"] != current["external_ref"]:
                raise AdminValidationError("company external_ref is immutable")
            result = await self.mutations.update_company(
                actor=self._actor(ctx),
                company_id=company_id,
                expected_version=int(body.get("expected_version", 0)),
                display_name=str(body.get("display_name", "")),
                legal_name=body.get("legal_name"),
                country_code=body.get("country_code"),
                enabled=_boolean(body, "enabled", True),
                is_default=_boolean(body, "is_default", False),
                reason=str(body.get("reason", "")),
                request_id=_request_id(request),
                idempotency_key=request.headers.get("idempotency-key", ""),
            )
            return JSONResponse(result)
        except Exception as exc:  # noqa: BLE001 - redact API boundary failures
            return self._mutation_error(exc)

    async def capability_refresh(self, request: Request):
        ctx = await self.authenticate(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        if self.mutations is None:
            return self._disabled()
        source_id = request.path_params["source_id"]
        if not ctx.can_admin_source(source_id, "PLATFORM_ADMIN", "SOURCE_ADMIN"):
            return self._denied()
        try:
            body = await _json_body(request)
            source = await self.repository.source_model(ctx, source_id)
            if source is None:
                return JSONResponse({"error": "SOURCE_NOT_FOUND"}, status_code=404)

            async def refresh():
                outcome = await self.runtime.capability_observer.refresh(
                    source_id=source_id,
                    access_token=ctx.token.token,
                    request_id=_request_id(request),
                )
                capabilities, drift = await self.runtime.registry.get_capabilities(
                    source_id,
                    request_id=outcome["request_id"],
                    observation_id=outcome["observation_id"],
                )
                if drift["drift_status"] != outcome["status"]:
                    raise RuntimeError("CAPABILITY_OBSERVATION_STATE_MISMATCH")
                return {**capabilities.as_dict(), **drift}

            result = await self.mutations.refresh_capabilities(
                actor=self._actor(ctx), source_id=source_id, reason=str(body.get("reason", "")),
                request_id=_request_id(request), idempotency_key=request.headers.get("idempotency-key", ""),
                refresh=refresh,
            )
            return JSONResponse(result)
        except Exception as exc:  # noqa: BLE001 - redact API boundary failures
            return self._mutation_error(exc)

    async def source_probe(self, request: Request):
        ctx = await self.authenticate(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        if ctx.source_scope("PLATFORM_ADMIN", "SOURCE_ADMIN") is not None:
            return self._denied()
        body: dict = {}
        try:
            body = await _json_body(request)
            result = await self.probe.probe(
                base_url=str(body.get("base_url", "")),
                username_secret_ref=str(body.get("username_secret_ref", "")),
                password_secret_ref=str(body.get("password_secret_ref", "")),
                display_name=str(body.get("display_name", "Admin source probe")),
                platform_version_hint=body.get("platform_version_hint"),
            )
            await self._audit_probe(ctx, request, body, "success", None)
            return JSONResponse(result)
        except Exception as exc:  # noqa: BLE001 - redact API boundary failures
            await self._audit_probe(ctx, request, body, "error",
                                    getattr(exc, "code", "ADMIN_DEPENDENCY_FAILED"))
            return self._mutation_error(exc)

    async def _audit_probe(self, ctx: AdminContext, request: Request, body: dict, outcome: str,
                           detail_code: str | None) -> None:
        """Probe evidence (A16): actor, target host only, outcome; never the URL or secrets."""
        if self.mutations is None:
            return
        try:
            host = (urlsplit(str(body.get("base_url", ""))).hostname or "")[:253] or None
            await self.mutations.record_admin_event(
                actor=self._actor(ctx), action="source.probe", target_type="source_probe",
                target_id=host, source_id=None, company_id=None,
                reason=str(body.get("reason") or "source connection probe")[:1000],
                request_id=_request_id(request), outcome=outcome, detail_code=detail_code,
                safe_change={"host": host},
            )
        except Exception:  # noqa: BLE001 - audit failure must not change the probe result
            logging.getLogger("uvicorn.error").warning("admin probe audit write failed")

    async def source_create(self, request: Request):
        ctx = await self.authenticate(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        if self.mutations is None:
            return self._disabled()
        if ctx.source_scope("PLATFORM_ADMIN", "SOURCE_ADMIN") is not None:
            return self._denied()
        try:
            body = await _json_body(request)
            async def preflight():
                # Browser probe results are never trusted; successful retries need no new I/O.
                await self.probe.probe(
                    base_url=str(body.get("base_url", "")),
                    username_secret_ref=str(body.get("username_secret_ref", "")),
                    password_secret_ref=str(body.get("password_secret_ref", "")),
                    display_name=str(body.get("display_name", "")),
                    platform_version_hint=body.get("platform_version_hint"),
                )
            result = await self.mutations.create_source(
                actor=self._actor(ctx),
                source_id=str(body.get("source_id", "")),
                display_name=str(body.get("display_name", "")),
                base_url=str(body.get("base_url", "")),
                username_secret_ref=str(body.get("username_secret_ref", "")),
                password_secret_ref=str(body.get("password_secret_ref", "")),
                tags=[str(item) for item in body.get("tags", [])],
                preflight=preflight,
                reason=str(body.get("reason", "")),
                request_id=_request_id(request),
                idempotency_key=request.headers.get("idempotency-key", ""),
            )
            return JSONResponse(result, status_code=201)
        except Exception as exc:  # noqa: BLE001 - redact API boundary failures
            return self._mutation_error(exc)

    async def company_create(self, request: Request):
        ctx = await self.authenticate(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        if self.mutations is None:
            return self._disabled()
        try:
            body = await _json_body(request)
            source_id = str(body.get("source_id", ""))
            if not ctx.can_admin_source(
                source_id, "PLATFORM_ADMIN", "SOURCE_ADMIN"
            ):
                return self._denied()
            result = await self.mutations.create_company(
                actor=self._actor(ctx),
                source_id=source_id,
                external_ref=str(body.get("external_ref", "")),
                display_name=str(body.get("display_name", "")),
                legal_name=body.get("legal_name"),
                country_code=body.get("country_code"),
                is_default=_boolean(body, "is_default", False),
                reason=str(body.get("reason", "")),
                request_id=_request_id(request),
                idempotency_key=request.headers.get("idempotency-key", ""),
            )
            return JSONResponse(result, status_code=201)
        except Exception as exc:  # noqa: BLE001 - redact API boundary failures
            return self._mutation_error(exc)

    async def grant_create(self, request: Request):
        ctx = await self.authenticate(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        if self.mutations is None:
            return self._disabled()
        try:
            body = await _json_body(request)
            source_id = str(body.get("source_id", ""))
            if not ctx.can_admin_source(source_id, "PLATFORM_ADMIN", "ACCESS_ADMIN"):
                return self._denied()
            company_raw = body.get("company_id")
            result = await self.mutations.create_grant(
                actor=self._actor(ctx),
                principal_kind=str(body.get("principal_kind", "")),
                principal_id=str(body.get("principal_id", "")),
                source_id=source_id,
                company_id=UUID(str(company_raw)) if company_raw else None,
                effect=str(body.get("effect", "allow")),
                expires_at=body.get("expires_at"),
                reason=str(body.get("reason", "")),
                request_id=_request_id(request),
                idempotency_key=request.headers.get("idempotency-key", ""),
            )
            return JSONResponse(result, status_code=201)
        except Exception as exc:  # noqa: BLE001 - redact API boundary failures
            return self._mutation_error(exc)

    async def grant_revoke(self, request: Request):
        ctx = await self.authenticate(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        if self.mutations is None:
            return self._disabled()
        if not ctx.has_role("PLATFORM_ADMIN", "ACCESS_ADMIN"):
            return self._denied()
        try:
            body = await _json_body(request)
            grant_id = UUID(request.path_params["grant_id"])
            # Scope is rechecked against the stored grant before mutation.
            if not await self.repository.visible_target(ctx, "grant", grant_id):
                return self._denied()
            result = await self.mutations.revoke_grant(
                actor=self._actor(ctx),
                grant_id=grant_id,
                expected_version=int(body.get("expected_version", 0)),
                reason=str(body.get("reason", "")),
                request_id=_request_id(request),
                idempotency_key=request.headers.get("idempotency-key", ""),
            )
            return JSONResponse(result)
        except Exception as exc:  # noqa: BLE001 - redact API boundary failures
            return self._mutation_error(exc)

    async def platform_role_create(self, request: Request):
        ctx = await self.authenticate(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        if self.mutations is None:
            return self._disabled()
        if ctx.source_scope("PLATFORM_ADMIN") is not None:
            return self._denied()
        guard = self._step_up_guard(ctx)
        if guard is not None:
            return guard
        try:
            body = await _json_body(request)
            result = await self.mutations.create_platform_role(
                actor=self._actor(ctx),
                principal_kind=str(body.get("principal_kind", "")),
                principal_id=str(body.get("principal_id", "")),
                role_name=str(body.get("role_name", "")),
                source_id=body.get("source_id"),
                expires_at=body.get("expires_at"),
                reason=str(body.get("reason", "")),
                request_id=_request_id(request),
                idempotency_key=request.headers.get("idempotency-key", ""),
            )
            return JSONResponse(result, status_code=201)
        except Exception as exc:  # noqa: BLE001 - redact API boundary failures
            return self._mutation_error(exc)

    async def platform_role_revoke(self, request: Request):
        ctx = await self.authenticate(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        if self.mutations is None:
            return self._disabled()
        if ctx.source_scope("PLATFORM_ADMIN") is not None:
            return self._denied()
        guard = self._step_up_guard(ctx)
        if guard is not None:
            return guard
        try:
            body = await _json_body(request)
            result = await self.mutations.revoke_platform_role(
                actor=self._actor(ctx),
                binding_id=UUID(request.path_params["binding_id"]),
                expected_version=int(body.get("expected_version", 0)),
                reason=str(body.get("reason", "")),
                request_id=_request_id(request),
                idempotency_key=request.headers.get("idempotency-key", ""),
            )
            return JSONResponse(result)
        except Exception as exc:  # noqa: BLE001 - redact API boundary failures
            return self._mutation_error(exc)

    async def business_role_assign(self, request: Request):
        ctx = await self.authenticate(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        if self.mutations is None:
            return self._disabled()
        try:
            body = await _json_body(request)
            source_id = str(body.get("source_id", ""))
            if not ctx.can_admin_source(source_id, "PLATFORM_ADMIN", "ACCESS_ADMIN"):
                return self._denied()
            company_raw = body.get("company_id")
            result = await self.mutations.assign_business_role(
                actor=self._actor(ctx),
                principal_kind=str(body.get("principal_kind", "")),
                principal_id=str(body.get("principal_id", "")),
                role_id=str(body.get("role_id", "")),
                source_id=source_id,
                company_id=UUID(str(company_raw)) if company_raw else None,
                expires_at=body.get("expires_at"),
                reason=str(body.get("reason", "")),
                request_id=_request_id(request),
                idempotency_key=request.headers.get("idempotency-key", ""),
            )
            return JSONResponse(result, status_code=201)
        except Exception as exc:  # noqa: BLE001 - redact API boundary failures
            return self._mutation_error(exc)

    async def business_role_revoke(self, request: Request):
        ctx = await self.authenticate(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        if self.mutations is None:
            return self._disabled()
        if not ctx.has_role("PLATFORM_ADMIN", "ACCESS_ADMIN"):
            return self._denied()
        try:
            assignment_id = UUID(request.path_params["assignment_id"])
            if not await self.repository.visible_target(ctx, "assignment", assignment_id):
                return self._denied()
            body = await _json_body(request)
            result = await self.mutations.revoke_business_role(
                actor=self._actor(ctx),
                assignment_id=assignment_id,
                expected_version=int(body.get("expected_version", 0)),
                reason=str(body.get("reason", "")),
                request_id=_request_id(request),
                idempotency_key=request.headers.get("idempotency-key", ""),
            )
            return JSONResponse(result)
        except Exception as exc:  # noqa: BLE001 - redact API boundary failures
            return self._mutation_error(exc)

    async def capability_override_create(self, request: Request):
        ctx = await self.authenticate(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        if self.mutations is None:
            return self._disabled()
        try:
            body = await _json_body(request)
            source_id = str(body.get("source_id", ""))
            if not ctx.can_admin_source(source_id, "PLATFORM_ADMIN", "ACCESS_ADMIN"):
                return self._denied()
            company_raw = body.get("company_id")
            result = await self.mutations.create_capability_override(
                actor=self._actor(ctx),
                principal_kind=str(body.get("principal_kind", "")),
                principal_id=str(body.get("principal_id", "")),
                capability_key=str(body.get("capability_key", "")),
                source_id=source_id,
                company_id=UUID(str(company_raw)) if company_raw else None,
                effect=str(body.get("effect", "")),
                expires_at=body.get("expires_at"),
                reason=str(body.get("reason", "")),
                request_id=_request_id(request),
                idempotency_key=request.headers.get("idempotency-key", ""),
            )
            return JSONResponse(result, status_code=201)
        except Exception as exc:  # noqa: BLE001 - redact API boundary failures
            return self._mutation_error(exc)

    async def capability_override_revoke(self, request: Request):
        ctx = await self.authenticate(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        if self.mutations is None:
            return self._disabled()
        if not ctx.has_role("PLATFORM_ADMIN", "ACCESS_ADMIN"):
            return self._denied()
        try:
            override_id = UUID(request.path_params["override_id"])
            if not await self.repository.visible_target(ctx, "override", override_id):
                return self._denied()
            body = await _json_body(request)
            result = await self.mutations.revoke_capability_override(
                actor=self._actor(ctx),
                override_id=override_id,
                expected_version=int(body.get("expected_version", 0)),
                reason=str(body.get("reason", "")),
                request_id=_request_id(request),
                idempotency_key=request.headers.get("idempotency-key", ""),
            )
            return JSONResponse(result)
        except Exception as exc:  # noqa: BLE001 - redact API boundary failures
            return self._mutation_error(exc)

    async def semantic_profile_create(self, request: Request):
        ctx = await self.authenticate(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        if self.mutations is None:
            return self._disabled()
        try:
            body = await _json_body(request)
            source_id = str(body.get("source_id", ""))
            if not ctx.can_admin_source(source_id, "PLATFORM_ADMIN", "PROFILE_ADMIN"):
                return self._denied()
            company_raw = body.get("company_id")
            result = await self.mutations.create_semantic_profile(
                actor=self._actor(ctx),
                source_id=source_id,
                company_id=UUID(str(company_raw)) if company_raw else None,
                preset_id=str(body.get("preset_id", "")),
                profile_name=str(body.get("profile_name", "")),
                profile_definition=body.get("profile_definition") or {},
                reason=str(body.get("reason", "")),
                request_id=_request_id(request),
                idempotency_key=request.headers.get("idempotency-key", ""),
            )
            return JSONResponse(result, status_code=201)
        except Exception as exc:  # noqa: BLE001 - redact API boundary failures
            return self._mutation_error(exc)

    async def semantic_mapping_create(self, request: Request):
        ctx = await self.authenticate(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        if self.mutations is None:
            return self._disabled()
        if not ctx.has_role("PLATFORM_ADMIN", "PROFILE_ADMIN"):
            return self._denied()
        try:
            profile_id = UUID(request.path_params["profile_id"])
            if not await self.repository.visible_target(ctx, "profile", profile_id):
                return self._denied()
            body = await _json_body(request)
            result = await self.mutations.add_semantic_mapping(
                actor=self._actor(ctx),
                profile_id=profile_id,
                canonical_concept=str(body.get("canonical_concept", "")),
                mapping_data=body.get("mapping") or {},
                evidence_data=body.get("evidence") or {},
                reason=str(body.get("reason", "")),
                request_id=_request_id(request),
                idempotency_key=request.headers.get("idempotency-key", ""),
            )
            return JSONResponse(result, status_code=201)
        except Exception as exc:  # noqa: BLE001 - redact API boundary failures
            return self._mutation_error(exc)

    async def semantic_profile_validate(self, request: Request):
        ctx = await self.authenticate(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        if self.mutations is None:
            return self._disabled()
        if not ctx.has_role("PLATFORM_ADMIN", "PROFILE_ADMIN"):
            return self._denied()
        try:
            profile_id = UUID(request.path_params["profile_id"])
            if not await self.repository.visible_target(ctx, "profile", profile_id):
                return self._denied()
            body = await _json_body(request)
            result = await self.mutations.validate_semantic_profile(
                actor=self._actor(ctx),
                profile_id=profile_id,
                validation_evidence_data=body.get("validation_evidence") or {},
                reason=str(body.get("reason", "")),
                request_id=_request_id(request),
                idempotency_key=request.headers.get("idempotency-key", ""),
            )
            return JSONResponse(result)
        except Exception as exc:  # noqa: BLE001 - redact API boundary failures
            return self._mutation_error(exc)

    async def semantic_profile_retire(self, request: Request):
        ctx = await self.authenticate(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        if self.mutations is None:
            return self._disabled()
        if not ctx.has_role("PLATFORM_ADMIN", "PROFILE_ADMIN"):
            return self._denied()
        try:
            profile_id = UUID(request.path_params["profile_id"])
            if not await self.repository.visible_target(ctx, "profile", profile_id):
                return self._denied()
            body = await _json_body(request)
            result = await self.mutations.retire_semantic_profile(
                actor=self._actor(ctx),
                profile_id=profile_id,
                reason=str(body.get("reason", "")),
                request_id=_request_id(request),
                idempotency_key=request.headers.get("idempotency-key", ""),
            )
            return JSONResponse(result)
        except Exception as exc:  # noqa: BLE001 - redact API boundary failures
            return self._mutation_error(exc)

    async def company_scope_mapping_create(self, request: Request):
        ctx = await self.authenticate(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        if self.mutations is None:
            return self._disabled()
        if not ctx.has_role("PLATFORM_ADMIN", "PROFILE_ADMIN"):
            return self._denied()
        try:
            body = await _json_body(request)
            profile_id = UUID(str(body.get("profile_id", "")))
            if not await self.repository.visible_target(ctx, "profile", profile_id):
                return self._denied()
            result = await self.mutations.create_company_scope_mapping(
                actor=self._actor(ctx),
                profile_id=profile_id,
                entity_set=str(body.get("entity_set", "")),
                company_property=str(body.get("company_property", "")),
                literal_kind=str(body.get("literal_kind", "")),
                reason=str(body.get("reason", "")),
                request_id=_request_id(request),
                idempotency_key=request.headers.get("idempotency-key", ""),
            )
            return JSONResponse(result, status_code=201)
        except Exception as exc:  # noqa: BLE001 - redact API boundary failures
            return self._mutation_error(exc)

    async def drift_ack(self, request: Request):
        ctx = await self.authenticate(request)
        if isinstance(ctx, JSONResponse):
            return ctx
        if self.mutations is None:
            return self._disabled()
        source_id = request.path_params["source_id"]
        if not ctx.can_admin_source(source_id, "PLATFORM_ADMIN", "SOURCE_ADMIN"):
            return self._denied()
        try:
            body = await _json_body(request)
            result = await self.mutations.acknowledge_drift(
                actor=self._actor(ctx),
                source_id=source_id,
                expected_fingerprint=str(body.get("expected_fingerprint", "")),
                reason=str(body.get("reason", "")),
                request_id=_request_id(request),
                idempotency_key=request.headers.get("idempotency-key", ""),
            )
            return JSONResponse(result)
        except Exception as exc:  # noqa: BLE001 - redact API boundary failures
            return self._mutation_error(exc)


def register_admin_routes(mcp, settings: Settings, runtime):
    if not settings.admin_api_enabled:
        return None
    api = AdminAPI(settings, runtime)
    routes = (
        ("/admin/v1/me", ["GET"], api.me),
        ("/admin/v1/overview", ["GET"], api.overview_view),
        ("/admin/v1/sources", ["GET"], api.sources),
        ("/admin/v1/sources/{source_id}", ["GET"], api.source_detail_view),
        ("/admin/v1/sources/{source_id}/tenant-binding", ["PUT"], api.source_tenant_bind),
        ("/admin/v1/companies/{company_id}/ledger-binding", ["PUT"], api.company_ledger_binding),
        ("/admin/v1/companies", ["GET"], api.companies),
        ("/admin/v1/intake/preview", ["POST"], api.intake_preview),
        ("/admin/v1/intake/manual-preview", ["POST"], api.intake_manual_preview),
        ("/admin/v1/companies/{company_id}", ["GET"], api.company_detail_view),
        ("/admin/v1/companies/{company_id}/changes", ["GET"], api.company_changes),
        ("/admin/v1/companies/{company_id}/changes/{change_id}", ["GET"], api.company_change_status),
        ("/admin/v1/capabilities", ["GET"], api.capabilities),
        ("/admin/v1/grants", ["GET"], api.grants),
        (
            "/admin/v1/platform-role-bindings",
            ["GET"],
            api.platform_role_bindings,
        ),
        ("/admin/v1/principals/resolve", ["GET"], api.principal_resolve),
        ("/admin/v1/effective-access", ["GET"], api.effective_access),
        ("/admin/v1/business-roles", ["GET"], api.business_roles),
        (
            "/admin/v1/business-role-assignments",
            ["GET"],
            api.business_role_assignments,
        ),
        ("/admin/v1/capability-overrides", ["GET"], api.capability_overrides),
        (
            "/admin/v1/company-scope-mappings",
            ["GET"],
            api.company_scope_mappings,
        ),
        ("/admin/v1/semantic-profiles", ["GET"], api.profiles),
        ("/admin/v1/semantic-profiles/{profile_id}", ["GET"], api.profile_detail),
        ("/admin/v1/audit", ["GET"], api.audit),
        ("/admin/v1/semantic-profiles", ["POST"], api.semantic_profile_create),
        (
            "/admin/v1/semantic-profiles/{profile_id}/mappings",
            ["POST"],
            api.semantic_mapping_create,
        ),
        (
            "/admin/v1/semantic-profiles/{profile_id}/validate",
            ["POST"],
            api.semantic_profile_validate,
        ),
        (
            "/admin/v1/semantic-profiles/{profile_id}/retire",
            ["POST"],
            api.semantic_profile_retire,
        ),
        ("/admin/v1/source-probes", ["POST"], api.source_probe),
        ("/admin/v1/sources", ["POST"], api.source_create),
        ("/admin/v1/sources/{source_id}", ["PATCH"], api.source_update),
        (
            "/admin/v1/sources/{source_id}/capability-refresh",
            ["POST"],
            api.capability_refresh,
        ),
        ("/admin/v1/companies", ["POST"], api.company_create),
        ("/admin/v1/companies/{company_id}", ["PATCH"], api.company_update),
        ("/admin/v1/grants", ["POST"], api.grant_create),
        ("/admin/v1/grants/{grant_id}/revoke", ["POST"], api.grant_revoke),
        ("/admin/v1/platform-role-bindings", ["POST"], api.platform_role_create),
        (
            "/admin/v1/platform-role-bindings/{binding_id}/revoke",
            ["POST"],
            api.platform_role_revoke,
        ),
        (
            "/admin/v1/business-role-assignments",
            ["POST"],
            api.business_role_assign,
        ),
        (
            "/admin/v1/business-role-assignments/{assignment_id}/revoke",
            ["POST"],
            api.business_role_revoke,
        ),
        (
            "/admin/v1/capability-overrides",
            ["POST"],
            api.capability_override_create,
        ),
        (
            "/admin/v1/capability-overrides/{override_id}/revoke",
            ["POST"],
            api.capability_override_revoke,
        ),
        (
            "/admin/v1/company-scope-mappings",
            ["POST"],
            api.company_scope_mapping_create,
        ),
        (
            "/admin/v1/sources/{source_id}/drift-acknowledgements",
            ["POST"],
            api.drift_ack,
        ),
    )
    for path, methods, handler in routes:
        async def guarded(request, _handler=handler):
            return await api.serve(request, _handler)
        mcp.custom_route(path, methods=methods)(guarded)

    if settings.admin_ui_enabled:
        mcp.custom_route("/admin", methods=["GET"])(api.admin_root)
        mcp.custom_route("/admin/", methods=["GET"])(api.admin_ui)
        mcp.custom_route("/admin/static/admin.js", methods=["GET"])(api.admin_js)
        for path, methods, handler in (
            ("/admin/login", ["GET"], api.login),
            ("/admin/callback", ["GET"], api.callback),
            ("/admin/logout", ["POST"], api.logout),
        ):
            async def browser_route(request, _handler=handler):
                return await api.serve(request, _handler)
            mcp.custom_route(path, methods=methods)(browser_route)
    return api
