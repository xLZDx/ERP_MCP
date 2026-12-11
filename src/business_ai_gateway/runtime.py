from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING

from redis.asyncio import Redis

from .adapters.onec.adapter import OneCAdapter
from .adapters.onec.client import OneCReadClient
from .adapters.onec.rsv_bridge import RSVDataBridgeClient
from .adapters.onec.sidecar_client import ODataSidecarClient
from .analytics_balance import ComBinding, load_com_bindings
from .audit import Audit
from .business_policy import CapabilityPolicy
from .capability_client import CapabilityObserverClient
from .company_scope import CompanyScopeResolver
from .db import Database
from .phase2.change_ledger.workbench_reader import WorkbenchLedgerReader
from .evidence_index import ApprovedEvidenceProvider
from .evidence_store import PrivateEvidenceStore
from .fixture_profiles import (
    ProvisionalProfiles,
    SyntheticFixtureProfiles,
    UnreconciledTestLaneProfiles,
)
from .observability import OperationalMetrics
from .rate_limit import RateLimiter
from .registry import Registry
from .secrets import build_secret_provider
from .settings import Settings

if TYPE_CHECKING:
    from .phase2.capture_loop import CaptureLoop
    from .phase2.capture_runtime import CaptureRuntime
    from .phase2.workbench_types import ViewerScope


class Runtime:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.metrics = OperationalMetrics()
        self.db = Database(settings.database_url)
        self.admin_db = (
            Database(settings.admin_control_database_url)
            if settings.admin_control_database_url
            else None
        )
        self.change_ledger_reader = (
            WorkbenchLedgerReader(settings.change_ledger_database_url.get_secret_value())
            if settings.change_ledger_database_url
            else None
        )
        self.capability_observer = CapabilityObserverClient(
            base_url=settings.capability_observer_url,
            token=(
                settings.capability_observer_token.get_secret_value()
                if settings.capability_observer_token
                else None
            ),
            production=settings.environment == "production",
            timeout_seconds=settings.capability_observer_timeout_seconds,
            ready_timeout_seconds=settings.http_timeout_seconds,
            max_response_bytes=settings.max_response_bytes,
            transport=None,
        )
        self.redis = Redis.from_url(settings.redis_url, decode_responses=True)
        self.synthetic_profiles = (
            SyntheticFixtureProfiles(
                settings.synthetic_fixture_profiles_file,
                settings.synthetic_fixture_profiles_sha256,
                environment=settings.environment,
            )
            if settings.synthetic_fixture_profiles_file
            else None
        )
        self.provisional_profiles = (
            ProvisionalProfiles(
                settings.provisional_profiles_file,
                settings.provisional_profiles_sha256,
                environment=settings.environment,
            )
            if settings.provisional_profiles_file
            else None
        )
        self.test_lane_profiles = (
            UnreconciledTestLaneProfiles(
                settings.test_lane_profiles_file,
                settings.test_lane_profiles_sha256,
                environment=settings.environment,
            )
            if settings.test_lane_profiles_file
            else None
        )
        self.registry = Registry(
            self.db,
            production=settings.environment == "production",
            allowed_source_hosts=settings.source_host_allowlist_items,
            synthetic_profiles=self.synthetic_profiles,
            machine_reconciled_sources=settings.machine_reconciled_source_items,
            provisional_profiles=self.provisional_profiles,
            test_lane_profiles=self.test_lane_profiles,
            test_lane_sources=settings.test_lane_unreconciled_source_items,
            test_lane_preferred_concepts=settings.test_lane_preferred_concept_items,
        )
        self.secrets = build_secret_provider(settings)
        self.audit = Audit(
            self.db, include_query=settings.audit_include_query, metrics=self.metrics
        )
        self.capability_policy = CapabilityPolicy(
            self.db,
            enabled=settings.business_capability_enforcement_enabled,
        )
        self.company_scope = CompanyScopeResolver(self.db)
        self.rate_limit = RateLimiter(self.redis, per_minute=settings.rate_limit_per_minute)
        self.evidence_provider = (
            ApprovedEvidenceProvider(PrivateEvidenceStore(Path(settings.evidence_store_root)),
                Path(settings.evidence_approval_index), settings.evidence_approval_sha256)
            if settings.evidence_store_root else None
        )
        self.onec_client = OneCReadClient(
            timeout_seconds=settings.http_timeout_seconds,
            max_response_bytes=settings.max_response_bytes,
            allowed_egress_cidrs=settings.source_egress_cidr_items,
        )
        self.odata_sidecar = (
            ODataSidecarClient(
                base_url=settings.odata_sidecar_url,
                token=settings.odata_sidecar_token.get_secret_value(),
                timeout_seconds=settings.http_timeout_seconds,
                max_response_bytes=settings.max_response_bytes,
                max_rows=settings.max_rows,
                allowed_egress_cidrs=settings.sidecar_egress_cidr_items,
            )
            if settings.odata_sidecar_url and settings.odata_sidecar_token
            else None
        )
        self.rsv_bridge = (
            RSVDataBridgeClient(
                executable=settings.rsv_bridge_executable,
                config_root=settings.rsv_bridge_config_root,
                timeout_seconds=settings.http_timeout_seconds,
                expected_executable_sha256=settings.rsv_bridge_executable_sha256,
                config_secret_loader=self.secrets.get if settings.rsv_bridge_config_secret_ref else None,
                config_secret_ref=settings.rsv_bridge_config_secret_ref,
            )
            if settings.rsv_bridge_executable and settings.rsv_bridge_config_root
            else None
        )
        self.onec = OneCAdapter(
            settings, self.secrets, self.onec_client, self.odata_sidecar, self.rsv_bridge
        )
        self._started = False
        self._lock = asyncio.Lock()
        self._com_client = None
        self._com_lock = asyncio.Lock()
        self._phase2_capture_runtime: CaptureRuntime | None = None

    def bind_dev_test_capture(self, *, scope: ViewerScope, source_id: str,
                              capture_loop: CaptureLoop) -> CaptureRuntime:
        """Explicitly bind a validated dev/test capture supervisor, never a public MCP tool."""
        if self.settings.environment not in {"development", "test"}:
            raise ValueError("CAPTURE_RUNTIME_ENVIRONMENT_REFUSED")
        if self._phase2_capture_runtime is not None:
            raise RuntimeError("CAPTURE_RUNTIME_ALREADY_BOUND")
        # Keep the optional composition out of production construction/imports.
        from .phase2.capture_runtime import CaptureRuntime

        self._phase2_capture_runtime = CaptureRuntime(
            environment=self.settings.environment, scope=scope,
            source_id=source_id, capture_loop=capture_loop,
        )
        return self._phase2_capture_runtime

    def com_bindings(self) -> tuple[ComBinding, ...]:
        """Operator-pinned COM bindings; absent settings mean no COM route (never an import error)."""
        if not self.settings.com_bindings_file:
            return ()
        return load_com_bindings(
            Path(self.settings.com_bindings_file), self.settings.com_bindings_sha256 or ""
        )

    async def com_client(self):
        """Lazy COM bridge client factory; None when the bridge is not configured."""
        if not (self.settings.com_bridge_url and self.settings.com_bridge_token_secret_ref):
            return None
        if self._com_client is None:
            async with self._com_lock:  # two first calls must not each build (and leak) a client
                if self._com_client is None:
                    from .adapters.onec.com_bridge_client import (
                        ComBridgeClient,  # lazy: optional route
                    )

                    token = await self.secrets.get(self.settings.com_bridge_token_secret_ref)
                    self._com_client = ComBridgeClient(
                        base_url=self.settings.com_bridge_url,
                        token=token,
                        timeout_seconds=self.settings.http_timeout_seconds,
                        max_response_bytes=self.settings.max_response_bytes,
                    )
        return self._com_client

    async def start(self):
        if self._started:
            return
        async with self._lock:
            if self._started:
                return
            await self.db.start()
            await self.db.assert_schema()
            if self.settings.environment == "production":
                await self.db.assert_runtime_role()
            if self.admin_db is not None:
                await self.admin_db.start()
                await self.admin_db.assert_schema()
                if self.settings.environment == "production":
                    await self.admin_db.assert_control_api_role()
            if self.change_ledger_reader is not None:
                await self.change_ledger_reader.start()
            if self.settings.admin_mutations_enabled and self.admin_db is None:
                raise RuntimeError("admin mutation database is not configured")
            if not await self.redis.ping():
                raise RuntimeError("redis unavailable")
            self._started = True

    async def ready(self) -> bool:
        await self.start()
        admin_ready = self.admin_db is None or await self.admin_db.ping()
        ledger_ready = (
            self.change_ledger_reader is None or await self.change_ledger_reader.ready()
        )
        capability_ready = (
            self.settings.environment != "production"
            and self.settings.capability_observer_url is None
        ) or await self.capability_observer.ready()
        return (await self.db.ping() and admin_ready and ledger_ready and capability_ready
                and bool(await self.redis.ping()))

    async def close(self):
        if self._phase2_capture_runtime is not None:
            await self._phase2_capture_runtime.close()
            self._phase2_capture_runtime = None
        await self.onec_client.close()
        if self._com_client is not None and hasattr(self._com_client, "close"):
            await self._com_client.close()
        if self.odata_sidecar is not None:
            await self.odata_sidecar.close()
        await self.redis.aclose()
        if self.admin_db is not None:
            await self.admin_db.close()
        if self.change_ledger_reader is not None:
            await self.change_ledger_reader.close()
        await self.capability_observer.close()
        await self.db.close()
        self._started = False
