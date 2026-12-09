from __future__ import annotations

import json
from datetime import UTC, datetime
from uuid import UUID

from .analytics_balance import ANALYTICS_BALANCE_CONCEPT, validate_analytics_balance_mapping
from .compatibility import (
    AdapterProfile,
    CapabilityUnsupported,
    CompatibilityStatus,
    OneCCapabilities,
)
from .counterparty_lookup import COUNTERPARTY_LOOKUP_CONCEPT, validate_counterparty_lookup_mapping
from .db import Database
from .duplicate_counterparties import DUPLICATE_CONCEPT, validate_duplicate_mapping
from .evidence_basis import (
    BASIS_NATIVE,
    EvidenceBasisError,
    check_machine_evidence_structure,
    stored_evidence_basis,
)
from .fixture_profiles import (
    MACHINE_AUDIT_CODE,
    MACHINE_PROFILE_KIND,
    PROVISIONAL_AUDIT_CODE,
    PROVISIONAL_PROFILE_KIND,
    PROVISIONAL_SOURCE_TAG,
    SYNTHETIC_AUDIT_CODE,
    SYNTHETIC_PROFILE_KIND,
    SYNTHETIC_SOURCE_TAG,
    TEST_LANE_AUDIT_CODE,
    TEST_LANE_PROFILE_KIND,
    ProvisionalProfiles,
    SyntheticFixtureProfiles,
    SyntheticFixtureUnavailable,
    UnreconciledTestLaneProfiles,
)
from .models import Company, Source, company_from_record, source_from_record
from .principal import Principal
from .semantic import (
    ACCOUNT_TURNOVERS_CONCEPT,
    ACCOUNTING_POSTING_ROWS_CONCEPT,
    BANK_BALANCE_CONCEPT,
    CASH_MOVEMENTS_CONCEPT,
    INVENTORY_BALANCE_CONCEPT,
    INVENTORY_MOVEMENTS_CONCEPT,
    PAYABLE_BALANCE_CONCEPT,
    RECEIVABLE_BALANCE_CONCEPT,
    SemanticMappingUnconfirmed,
    SemanticProfileStale,
    SemanticProfileUnavailable,
    canonical_fingerprint,
    capability_evidence_fingerprint,
    require_profile_capabilities,
    require_usable_semantic_profile,
    validate_account_turnovers_mapping,
    validate_accounting_posting_rows_mapping,
    validate_bank_balance_mapping,
    validate_cash_movements_mapping,
    validate_document_mapping,
    validate_inventory_balance_mapping,
    validate_inventory_movements_mapping,
    validate_settlement_balance_mapping,
)
from .settlement_collector import OPEN_ITEMS_CONCEPTS, validate_open_items_mapping


class AccessDenied(PermissionError):
    pass


class Registry:
    def __init__(
        self,
        db: Database,
        *,
        production: bool,
        allowed_source_hosts: tuple[str, ...] = (),
        synthetic_profiles: SyntheticFixtureProfiles | None = None,
        machine_reconciled_sources: tuple[str, ...] = (),
        provisional_profiles: ProvisionalProfiles | None = None,
        test_lane_profiles: UnreconciledTestLaneProfiles | None = None,
        test_lane_sources: tuple[str, ...] = (),
        test_lane_preferred_concepts: tuple[str, ...] = (),
    ):
        if production and test_lane_preferred_concepts:
            raise ValueError("TEST_LANE_PREFERRED_CONCEPTS_FORBIDDEN_IN_PRODUCTION")
        if production and synthetic_profiles is not None:
            raise ValueError("SYNTHETIC_FIXTURE_PROFILES_FORBIDDEN_IN_PRODUCTION")
        if production and machine_reconciled_sources:
            raise ValueError("MACHINE_RECONCILED_SOURCES_FORBIDDEN_IN_PRODUCTION")
        if production and provisional_profiles is not None:
            raise ValueError("PROVISIONAL_PROFILES_FORBIDDEN_IN_PRODUCTION")
        if production and (test_lane_profiles is not None or test_lane_sources):
            raise ValueError("TEST_LANE_PROFILES_FORBIDDEN_IN_PRODUCTION")
        self.machine_reconciled_sources = frozenset(machine_reconciled_sources)
        self.provisional_profiles = provisional_profiles
        self.synthetic_profiles = synthetic_profiles
        self.provisional_profiles = provisional_profiles
        self.test_lane_profiles = test_lane_profiles
        self.test_lane_sources = frozenset(test_lane_sources)
        self.test_lane_preferred_concepts = frozenset(test_lane_preferred_concepts)
        self.db = db
        self.production = production
        self.allowed_source_hosts = allowed_source_hosts

    async def list_allowed(self, principal: Principal) -> list[Source]:
        rows = await self.db.require_pool().fetch(
            """
            SELECT DISTINCT s.*
            FROM bag.sources s
            JOIN bag.access_grants g
              ON (g.source_id = s.source_id OR g.all_sources = TRUE)
            WHERE s.enabled = TRUE
              AND g.effect = 'allow'
              AND g.revoked_at IS NULL
              AND (g.expires_at IS NULL OR g.expires_at > now())
              AND (
                    (g.principal_kind = 'subject' AND g.principal_id = $1)
                 OR (g.principal_kind = 'group' AND g.principal_id = ANY($2::text[]))
              )
              AND NOT EXISTS (
                  SELECT 1 FROM bag.access_grants denied
                  WHERE denied.effect = 'deny'
                    AND denied.revoked_at IS NULL
                    AND (denied.expires_at IS NULL OR denied.expires_at > now())
                    AND (denied.source_id = s.source_id OR denied.all_sources = TRUE)
                    AND (
                          (denied.principal_kind = 'subject' AND denied.principal_id = $1)
                       OR (denied.principal_kind = 'group' AND denied.principal_id = ANY($2::text[]))
                    )
              )
            ORDER BY s.source_id
            """,
            principal.subject,
            list(principal.groups),
        )
        result = [source_from_record(row) for row in rows]
        for source in result:
            source.validate_runtime(
                production=self.production, allowed_source_hosts=self.allowed_source_hosts
            )
        return result

    async def require_source(self, principal: Principal, source_id: str) -> Source:
        row = await self.db.require_pool().fetchrow(
            """
            SELECT DISTINCT s.*
            FROM bag.sources s
            JOIN bag.access_grants g
              ON (g.source_id = s.source_id OR g.all_sources = TRUE)
            WHERE s.source_id = $1
              AND s.enabled = TRUE
              AND g.effect = 'allow'
              AND g.company_id IS NULL
              AND g.revoked_at IS NULL
              AND (g.expires_at IS NULL OR g.expires_at > now())
              AND (
                    (g.principal_kind = 'subject' AND g.principal_id = $2)
                 OR (g.principal_kind = 'group' AND g.principal_id = ANY($3::text[]))
              )
              AND NOT EXISTS (
                  SELECT 1 FROM bag.access_grants denied
                  WHERE denied.effect = 'deny'
                    AND denied.revoked_at IS NULL
                    AND (denied.expires_at IS NULL OR denied.expires_at > now())
                    AND (denied.source_id = s.source_id OR denied.all_sources = TRUE)
                    AND (
                          (denied.principal_kind = 'subject' AND denied.principal_id = $2)
                       OR (denied.principal_kind = 'group' AND denied.principal_id = ANY($3::text[]))
                    )
              )
            """,
            source_id,
            principal.subject,
            list(principal.groups),
        )
        if row is None:
            raise AccessDenied(f"no access to source {source_id!r}")
        source = source_from_record(row)
        source.validate_runtime(
            production=self.production, allowed_source_hosts=self.allowed_source_hosts
        )
        return source

    async def list_allowed_companies(self, principal: Principal, source_id: str) -> list[Company]:
        """List only enabled companies covered by an active source/company grant."""
        rows = await self.db.require_pool().fetch(
            """
            SELECT DISTINCT c.*
            FROM bag.companies c
            JOIN bag.sources s ON s.source_id = c.source_id
            JOIN bag.access_grants g
              ON (g.source_id = c.source_id OR g.all_sources = TRUE)
             AND (g.company_id IS NULL OR g.company_id = c.company_id)
            WHERE c.source_id = $1
              AND c.enabled = TRUE
              AND s.enabled = TRUE
              -- Source-wide grants and global grants both include all companies.
              AND g.effect = 'allow'
              AND g.revoked_at IS NULL
              AND (g.expires_at IS NULL OR g.expires_at > now())
              AND (
                    (g.principal_kind = 'subject' AND g.principal_id = $2)
                 OR (g.principal_kind = 'group' AND g.principal_id = ANY($3::text[]))
              )
              AND NOT EXISTS (
                  SELECT 1 FROM bag.access_grants denied
                  WHERE denied.effect = 'deny'
                    AND denied.revoked_at IS NULL
                    AND (denied.expires_at IS NULL OR denied.expires_at > now())
                    AND (denied.source_id = c.source_id OR denied.all_sources = TRUE)
                    AND (denied.company_id IS NULL OR denied.company_id = c.company_id)
                    AND (
                          (denied.principal_kind = 'subject' AND denied.principal_id = $2)
                       OR (denied.principal_kind = 'group' AND denied.principal_id = ANY($3::text[]))
                    )
              )
            ORDER BY c.display_name, c.company_id
            """,
            source_id,
            principal.subject,
            list(principal.groups),
        )
        return [company_from_record(row) for row in rows]

    async def require_company(
        self, principal: Principal, source_id: str, company_id: UUID
    ) -> Company:
        """Resolve an enabled company only when a source-wide or matching company grant exists."""
        row = await self.db.require_pool().fetchrow(
            """
            SELECT DISTINCT c.*
            FROM bag.companies c
            JOIN bag.sources s ON s.source_id = c.source_id
            JOIN bag.access_grants g
              ON (g.source_id = c.source_id OR g.all_sources = TRUE)
             AND (g.company_id IS NULL OR g.company_id = c.company_id)
            WHERE c.source_id = $1
              AND c.company_id = $2
              AND c.enabled = TRUE
              AND s.enabled = TRUE
              -- Source-wide grants and global grants both include all companies.
              AND g.effect = 'allow'
              AND g.revoked_at IS NULL
              AND (g.expires_at IS NULL OR g.expires_at > now())
              AND (
                    (g.principal_kind = 'subject' AND g.principal_id = $3)
                 OR (g.principal_kind = 'group' AND g.principal_id = ANY($4::text[]))
              )
              AND NOT EXISTS (
                  SELECT 1 FROM bag.access_grants denied
                  WHERE denied.effect = 'deny'
                    AND denied.revoked_at IS NULL
                    AND (denied.expires_at IS NULL OR denied.expires_at > now())
                    AND (denied.source_id = c.source_id OR denied.all_sources = TRUE)
                    AND (denied.company_id IS NULL OR denied.company_id = c.company_id)
                    AND (
                          (denied.principal_kind = 'subject' AND denied.principal_id = $3)
                       OR (denied.principal_kind = 'group' AND denied.principal_id = ANY($4::text[]))
                    )
              )
            """,
            source_id,
            company_id,
            principal.subject,
            list(principal.groups),
        )
        if row is None:
            raise AccessDenied("no access to company")
        return company_from_record(row)

    async def require_source_for_company(
        self, principal: Principal, source_id: str, company_id: UUID
    ) -> Source:
        """Resolve a source using only a source-wide or exact-company grant."""
        row = await self.db.require_pool().fetchrow(
            """
            SELECT DISTINCT s.*
            FROM bag.sources s
            JOIN bag.companies c ON c.source_id=s.source_id
            JOIN bag.access_grants g
              ON (g.source_id=s.source_id OR g.all_sources=TRUE)
             AND (g.company_id IS NULL OR g.company_id=c.company_id)
            WHERE s.source_id=$1 AND c.company_id=$2
              AND s.enabled=TRUE AND c.enabled=TRUE
              AND g.effect='allow' AND g.revoked_at IS NULL
              AND (g.expires_at IS NULL OR g.expires_at>now())
              AND (
                    (g.principal_kind='subject' AND g.principal_id=$3)
                 OR (g.principal_kind='group' AND g.principal_id=ANY($4::text[]))
              )
              AND NOT EXISTS (
                SELECT 1 FROM bag.access_grants denied
                WHERE denied.effect='deny' AND denied.revoked_at IS NULL
                  AND (denied.expires_at IS NULL OR denied.expires_at>now())
                  AND (denied.source_id=s.source_id OR denied.all_sources=TRUE)
                  AND (denied.company_id IS NULL OR denied.company_id=c.company_id)
                  AND (
                        (denied.principal_kind='subject' AND denied.principal_id=$3)
                     OR (denied.principal_kind='group' AND denied.principal_id=ANY($4::text[]))
                  )
              )
            """,
            source_id,
            company_id,
            principal.subject,
            list(principal.groups),
        )
        if row is None:
            raise AccessDenied("no access to source/company scope")
        source = source_from_record(row)
        source.validate_runtime(
            production=self.production, allowed_source_hosts=self.allowed_source_hosts
        )
        return source

    @staticmethod
    def check_concept_mapping(concept: str, mapping: dict) -> list:
        """Single validator chain shared by DB-validated and fixture profiles."""
        required = mapping.get("required_register_capabilities", [])
        if concept == ACCOUNT_TURNOVERS_CONCEPT:
            entity_set, method = validate_account_turnovers_mapping(mapping)
            if required != [{"entity_set": entity_set, "method": method}]:
                raise SemanticMappingUnconfirmed(
                    "mapping capability dependency is missing or mismatched"
                )
        elif concept in {"sales", "purchases"}:
            validate_document_mapping(concept, mapping)
            if required:
                raise SemanticMappingUnconfirmed(
                    "document-list mapping must not declare register capabilities"
                )
        elif concept == INVENTORY_BALANCE_CONCEPT:
            entity_set, method = validate_inventory_balance_mapping(mapping)
            if required != [{"entity_set": entity_set, "method": method}]:
                raise SemanticMappingUnconfirmed(
                    "inventory mapping capability dependency is missing or mismatched"
                )
        elif concept == INVENTORY_MOVEMENTS_CONCEPT:
            validate_inventory_movements_mapping(mapping)
            if required:
                raise SemanticMappingUnconfirmed(
                    "inventory movement record-set mapping cannot claim virtual-table methods"
                )
        elif concept == ACCOUNTING_POSTING_ROWS_CONCEPT:
            validate_accounting_posting_rows_mapping(mapping)
            if required:
                raise SemanticMappingUnconfirmed(
                    "accounting posting record-set mapping cannot claim virtual-table methods"
                )
        elif concept == CASH_MOVEMENTS_CONCEPT:
            validate_cash_movements_mapping(mapping)
            if required:
                raise SemanticMappingUnconfirmed(
                    "cash movement record-set mapping cannot claim virtual-table methods"
                )
        elif concept == BANK_BALANCE_CONCEPT:
            entity_set, method = validate_bank_balance_mapping(mapping)
            if required != [{"entity_set": entity_set, "method": method}]:
                raise SemanticMappingUnconfirmed(
                    "bank mapping capability dependency is missing or mismatched"
                )
        elif concept in {RECEIVABLE_BALANCE_CONCEPT, PAYABLE_BALANCE_CONCEPT}:
            entity_set, method = validate_settlement_balance_mapping(concept, mapping)
            if required != [{"entity_set": entity_set, "method": method}]:
                raise SemanticMappingUnconfirmed(
                    "settlement mapping capability dependency is missing or mismatched"
                )
        elif concept in OPEN_ITEMS_CONCEPTS:
            validate_open_items_mapping(concept, mapping)
            if required:
                raise SemanticMappingUnconfirmed(
                    "open-item record-set mapping cannot claim virtual-table methods"
                )
        elif concept == DUPLICATE_CONCEPT:
            validate_duplicate_mapping(mapping)
            if required:
                raise SemanticMappingUnconfirmed(
                    "duplicate-counterparty mapping cannot claim virtual-table methods"
                )
        elif concept == ANALYTICS_BALANCE_CONCEPT:
            validate_analytics_balance_mapping(mapping)
        elif concept == COUNTERPARTY_LOOKUP_CONCEPT:
            validate_counterparty_lookup_mapping(mapping)
        else:
            raise SemanticMappingUnconfirmed(f"semantic concept is not runtime-enabled: {concept}")
        return required

    async def require_semantic_mapping(
        self, source_id: str, company_id: UUID, concept: str
    ) -> dict:
        """Load only an exact-company validated and explicitly confirmed mapping."""
        if (
            not self.production
            and concept in self.test_lane_preferred_concepts
            and source_id in self.test_lane_sources
        ):
            # Test lane only: an operator-listed concept is served from the pinned L1 file even when a
            # validated DB profile exists, so a lane can read accounts the single validated profile does
            # not cover. Falls through to the normal path when the file does not pin this concept.
            try:
                return await self._test_lane_mapping(
                    source_id, company_id, concept, bypass_db_shadow=True
                )
            except SemanticProfileUnavailable:
                pass
        row = await self.db.require_pool().fetchrow(
            """
            SELECT p.source_id, p.company_id, p.status AS profile_status,
                   p.profile_id, p.metadata_fingerprint, p.capability_fingerprint,
                   p.profile_fingerprint,
                   p.validation_evidence_json, m.mapping_json, m.mapping_status,
                   m.confidence, c.metadata_fingerprint AS current_metadata_fingerprint,
                   c.register_capabilities_json, c.drift_status
            FROM bag.semantic_profiles p
            JOIN bag.semantic_mappings m ON m.profile_id=p.profile_id
            JOIN bag.source_capabilities c ON c.source_id=p.source_id
            WHERE p.source_id=$1 AND p.company_id=$2
              AND p.status='VALIDATED'
              AND m.canonical_concept=$3
            ORDER BY coalesce(p.validation_evidence_json ? 'machine_scope', false) ASC,
                     p.profile_version DESC, p.validated_at DESC NULLS LAST, p.profile_id
            LIMIT 1
            """,
            source_id,
            company_id,
            concept,
        )
        if row is None:
            return await self._fallback_mapping(source_id, company_id, concept)
        if (
            row["drift_status"] != "STABLE"
            or row["metadata_fingerprint"] != row["current_metadata_fingerprint"]
        ):
            raise SemanticProfileStale(
                "account-turnover profile is stale or source drift is unacknowledged"
            )
        capability_profile = row["register_capabilities_json"]
        if isinstance(capability_profile, str):
            capability_profile = json.loads(capability_profile)
        if capability_evidence_fingerprint(capability_profile) != row["capability_fingerprint"]:
            raise SemanticProfileStale("account-turnover capability evidence changed")
        if row["mapping_status"] != "CONFIRMED" or row["confidence"] != "HIGH":
            raise SemanticMappingUnconfirmed(
                "account-turnover mapping has not been operator-confirmed"
            )
        mapping = row["mapping_json"]
        if isinstance(mapping, str):
            mapping = json.loads(mapping)
        required = self.check_concept_mapping(concept, mapping)
        validation_evidence = row["validation_evidence_json"]
        if isinstance(validation_evidence, str):
            validation_evidence = json.loads(validation_evidence)
        try:
            basis = stored_evidence_basis(validation_evidence)
        except EvidenceBasisError as exc:
            raise SemanticProfileUnavailable(f"profile evidence is inconsistent: {exc}") from exc
        machine = basis != BASIS_NATIVE
        if machine:
            await self._require_machine_profile(
                row,
                source_id=source_id,
                company_id=company_id,
                concept=concept,
                mapping=mapping,
                validation_evidence=validation_evidence,
                capability_profile=capability_profile,
            )
        require_usable_semantic_profile(
            {
                "source_id": row["source_id"],
                "company_id": row["company_id"],
                "status": row["profile_status"],
                "metadata_fingerprint": row["metadata_fingerprint"],
                "validation_evidence": validation_evidence,
            },
            source_id=source_id,
            company_id=company_id,
            metadata_fingerprint=row["current_metadata_fingerprint"],
            drift_status=row["drift_status"],
            allow_machine=machine,
        )
        if concept != ANALYTICS_BALANCE_CONCEPT:  # route selection judges this capability (ADR-0008)
            require_profile_capabilities(
                required,
                capability_profile,
                source_id=source_id,
                metadata_fingerprint=row["current_metadata_fingerprint"],
            )
        return {
            "profile_kind": MACHINE_PROFILE_KIND if machine else "VALIDATED_NATIVE",
            "audit_detail_code": MACHINE_AUDIT_CODE if machine else None,
            "source_id": row["source_id"],
            "company_id": row["company_id"],
            "metadata_fingerprint": row["metadata_fingerprint"],
            "profile_fingerprint": row["profile_fingerprint"],
            "mapping": mapping,
            "register_capabilities": capability_profile,
        }

    async def _require_machine_profile(
        self,
        row,
        *,
        source_id: str,
        company_id: UUID,
        concept: str,
        mapping: dict,
        validation_evidence,
        capability_profile: dict,
    ) -> None:
        """Gate for machine two-source reconciled profiles: test lane, allow-listed source, one concept only."""
        if (
            self.production
            or source_id not in self.machine_reconciled_sources
            or concept != ANALYTICS_BALANCE_CONCEPT
        ):
            raise SemanticProfileUnavailable(
                "machine-reconciled profile is not enabled for this source or concept"
            )
        try:
            check_machine_evidence_structure(
                validation_evidence,
                source_id=source_id,
                company_id=str(company_id),
                concept=concept,
                mapping=mapping,
                metadata_fingerprint=row["metadata_fingerprint"],
                capability_fingerprint=row["capability_fingerprint"],
            )
        except EvidenceBasisError as exc:
            raise SemanticProfileUnavailable(f"machine evidence is not usable: {exc}") from exc
        count = await self.db.require_pool().fetchval(
            """
            SELECT count(*) FROM bag.semantic_mappings WHERE profile_id=$1
            """,
            row["profile_id"],
        )
        if count != 1:
            raise SemanticProfileUnavailable(
                "machine-reconciled profile must carry exactly one confirmed mapping"
            )

    async def _fallback_mapping(self, source_id: str, company_id: UUID, concept: str) -> dict:
        """No VALIDATED DB row: prefer an explicitly enabled lane, then other pinned profiles."""
        if source_id in self.test_lane_sources:
            return await self._test_lane_mapping(source_id, company_id, concept)
        try:
            return await self._synthetic_mapping(source_id, company_id, concept)
        except SemanticProfileUnavailable as refusal:
            if self.provisional_profiles is None:
                raise
            try:
                return await self._pinned_mapping(
                    self.provisional_profiles, PROVISIONAL_SOURCE_TAG, PROVISIONAL_PROFILE_KIND,
                    PROVISIONAL_AUDIT_CODE, source_id, company_id, concept,
                )
            except SemanticProfileStale:
                raise  # drift is a specific, actionable reason and must not be flattened
            except SemanticProfileUnavailable:
                raise refusal from None

    async def _test_lane_mapping(
        self, source_id: str, company_id: UUID, concept: str, *, bypass_db_shadow: bool = False
    ) -> dict:
        """Use L1 mappings only for a source explicitly allow-listed in the test environment."""
        return await self._pinned_mapping(
            self.test_lane_profiles, None, TEST_LANE_PROFILE_KIND,
            TEST_LANE_AUDIT_CODE, source_id, company_id, concept,
            bypass_db_shadow=bypass_db_shadow,
        )

    async def _synthetic_mapping(self, source_id: str, company_id: UUID, concept: str) -> dict:
        """Test-only reviewed fixture profile; consulted only when no VALIDATED DB row exists."""
        return await self._pinned_mapping(
            self.synthetic_profiles, SYNTHETIC_SOURCE_TAG, SYNTHETIC_PROFILE_KIND,
            SYNTHETIC_AUDIT_CODE, source_id, company_id, concept,
        )

    async def _pinned_mapping(
        self, provider, source_tag: str | None, profile_kind: str, audit_code: str,
        source_id: str, company_id: UUID, concept: str,
        *, bypass_db_shadow: bool = False,
    ) -> dict:
        """Shared pinned-provider lookup; a DB profile of any live status shadows it.

        ``bypass_db_shadow`` is used only by the test-lane preferred-concept branch (never in production)
        and lifts the shadow only for VALIDATED profiles; any other live status still refuses.
        """
        unavailable = f"no validated {concept} profile exists for this exact source/company"
        if self.production or provider is None:
            raise SemanticProfileUnavailable(unavailable)
        row = await self.db.require_pool().fetchrow(
            """
            SELECT s.tags, s.enabled, c.metadata_fingerprint AS current_metadata_fingerprint,
                   c.register_capabilities_json, c.drift_status
            FROM bag.sources s
            JOIN bag.source_capabilities c ON c.source_id=s.source_id
            WHERE s.source_id=$1
            """,
            source_id,
        )
        if row is None or not row["enabled"] or (
            source_tag is not None and source_tag not in (row["tags"] or [])
        ):
            raise SemanticProfileUnavailable(unavailable)
        # Any live (non-retired) DB profile for this scope/concept means the DB is authoritative:
        # a stale/invalid/unvalidated row must never silently fall through to a fixture.
        shadowed = await self.db.require_pool().fetchval(
            """
            SELECT EXISTS (
              SELECT 1 FROM bag.semantic_profiles p
              JOIN bag.semantic_mappings m ON m.profile_id=p.profile_id
              WHERE p.source_id=$1 AND p.company_id=$2 AND m.canonical_concept=$3
                AND p.status <> 'RETIRED'
                AND ($4::boolean IS NOT TRUE OR p.status <> 'VALIDATED')
            )
            """,
            source_id,
            company_id,
            concept,
            bypass_db_shadow,
        )
        if shadowed:
            raise SemanticProfileUnavailable(unavailable)
        try:
            if source_id not in provider.listed_sources():
                raise SemanticProfileUnavailable(unavailable)
            mapping = provider.lookup(source_id, company_id, concept)
            pinned = provider.pinned_metadata_fingerprint(source_id)
        except SyntheticFixtureUnavailable:
            raise SemanticProfileUnavailable(unavailable) from None
        if row["drift_status"] != "STABLE" or pinned != row["current_metadata_fingerprint"]:
            raise SemanticProfileStale("fixture profile does not match the live source metadata")
        required = self.check_concept_mapping(concept, mapping)
        capability_profile = row["register_capabilities_json"]
        if isinstance(capability_profile, str):
            capability_profile = json.loads(capability_profile)
        if concept != ANALYTICS_BALANCE_CONCEPT:
            require_profile_capabilities(
                required,
                capability_profile,
                source_id=source_id,
                metadata_fingerprint=row["current_metadata_fingerprint"],
            )
        profile = {
            "profile_kind": profile_kind,
            "audit_detail_code": audit_code,
            "source_id": source_id,
            "company_id": company_id,
            "metadata_fingerprint": pinned,
            "profile_fingerprint": provider.profile_fingerprint(
                source_id, company_id, concept, mapping
            ),
            "mapping": mapping,
            "register_capabilities": capability_profile,
        }
        if profile_kind == PROVISIONAL_PROFILE_KIND:
            profile["reconciliation_basis"] = provider.reconciliation
        return profile

    async def require_account_turnovers_mapping(self, source_id: str, company_id: UUID) -> dict:
        return await self.require_semantic_mapping(source_id, company_id, ACCOUNT_TURNOVERS_CONCEPT)

    async def get_capabilities(
        self,
        source_id: str,
        *,
        request_id: str | None = None,
        observation_id: int | None = None,
    ) -> tuple[OneCCapabilities, dict]:
        if (request_id is None) != (observation_id is None):
            raise ValueError("request and observation IDs must be supplied together")
        if request_id is not None:
            query = """
                SELECT source_id, metadata_fingerprint, platform_version,
                       compatibility_status, adapter_profile, metadata_supported,
                       json_supported, atom_supported, expand_supported, entity_set_count,
                       evidence_json, register_capabilities_json, previous_metadata_fingerprint,
                       drift_status, drift_detected_at, drift_acknowledged_at
                FROM bag.read_accepted_capability_observation($1, $2::uuid, $3::bigint)
            """
            args = (source_id, request_id, observation_id)
        else:
            query = """
                SELECT source_id, metadata_fingerprint, platform_version,
                       compatibility_status, adapter_profile, metadata_supported,
                       json_supported, atom_supported, expand_supported, entity_set_count,
                       evidence_json, register_capabilities_json, previous_metadata_fingerprint,
                       drift_status, drift_detected_at, drift_acknowledged_at
                FROM bag.source_capabilities WHERE source_id=$1
            """
            args = (source_id,)
        row = await self.db.require_pool().fetchrow(
            query,
            *args,
        )
        if row is None:
            raise CapabilityUnsupported("CAPABILITY_OBSERVATION_NOT_AVAILABLE")
        evidence = row["evidence_json"]
        if isinstance(evidence, str):
            evidence = json.loads(evidence)
        register_capabilities = row["register_capabilities_json"]
        if isinstance(register_capabilities, str):
            register_capabilities = json.loads(register_capabilities)
        capabilities = OneCCapabilities(
            source_id=row["source_id"],
            platform_version=row["platform_version"],
            metadata_fingerprint=row["metadata_fingerprint"],
            metadata_supported=row["metadata_supported"],
            json_supported=row["json_supported"],
            atom_supported=row["atom_supported"],
            expand_supported=row["expand_supported"],
            entity_set_count=row["entity_set_count"],
            adapter_profile=AdapterProfile(row["adapter_profile"]),
            compatibility_status=CompatibilityStatus(row["compatibility_status"]),
            evidence=evidence or {},
            register_capabilities=register_capabilities or {},
        )
        return capabilities, {
            "drift_status": row["drift_status"],
            "previous_metadata_fingerprint": row["previous_metadata_fingerprint"],
            "drift_detected_at": (
                row["drift_detected_at"].isoformat() if row["drift_detected_at"] else None
            ),
            "drift_acknowledged_at": (
                row["drift_acknowledged_at"].isoformat() if row["drift_acknowledged_at"] else None
            ),
            "source_capability_evidence": (evidence or {}).get("semantic_capabilities", {}),
        }

    async def record_semantic_capability_evidence(
        self,
        *,
        source_id: str,
        concept: str,
        entity_set: str,
        metadata_fingerprint: str,
        reason: str,
        expected_properties: list[str] | None = None,
        missing_properties: list[str] | None = None,
    ) -> dict:
        """Persist source-specific negative evidence without mutating sidecar register evidence."""
        if reason not in {"ENTITY_SET_ABSENT", "PROPERTY_ABSENT", "PROPERTIES_UNCONFIRMED"}:
            raise ValueError("unsupported capability evidence reason")
        evidence_key = canonical_fingerprint(
            {
                "source_id": source_id,
                "concept": concept,
                "entity_set": entity_set,
                "expected_properties": sorted(set(expected_properties or [])),
            }
        )
        item = {
            "source_id": source_id,
            "concept": concept,
            "entity_set": entity_set,
            "metadata_fingerprint": metadata_fingerprint,
            "checked_at": datetime.now(UTC).isoformat(),
            "status": "UNSUPPORTED",
            "reason": reason,
            "expected_properties": sorted(set(expected_properties or [])),
            "missing_properties": sorted(set(missing_properties or [])),
        }
        row = await self.db.require_pool().fetchrow(
            """
            UPDATE bag.source_capabilities
            SET evidence_json=jsonb_set(
                COALESCE(evidence_json, '{}'::jsonb),
                '{semantic_capabilities}',
                COALESCE(evidence_json->'semantic_capabilities', '{}'::jsonb)
                  || jsonb_build_object($2::text, $3::jsonb),
                true
            )
            WHERE source_id=$1 AND metadata_fingerprint=$4 AND drift_status='STABLE'
            RETURNING evidence_json
            """,
            source_id,
            evidence_key,
            json.dumps(item, ensure_ascii=False),
            metadata_fingerprint,
        )
        if row is None:
            raise SemanticProfileStale(
                "cannot persist capability evidence for stale/unacknowledged source metadata"
            )
        evidence = row["evidence_json"]
        if isinstance(evidence, str):
            evidence = json.loads(evidence)
        return evidence.get("semantic_capabilities", {})
