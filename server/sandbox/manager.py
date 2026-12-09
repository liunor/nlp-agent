"""Phase 2 Sandbox Manager: the only application component allowed to invoke Docker.

It deliberately separates short database transactions from slower Docker I/O.
The HTTP application uses leases; a separately deployed Manager owns this class.
"""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import math
import time
import os

from uuid import uuid4
from sqlalchemy import and_, exists, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from configs.settings import settings

from server.infrastructure.mysql.models import (
    SandboxEnvironmentModel,
    SandboxExecutionModel,
    SandboxLeaseModel,
    SandboxRuntimeInstanceModel,
    SessionModel,
    UserModel,
)

from .contracts import SandboxCapacityError, SandboxScope, SandboxStartupError
from .docker_runtime import DockerRuntimeAdapter
from .faults import SandboxFaultInjector
from .host_budget import host_budget_lock
from .optimization import AdaptivePoolPolicy, host_capacity_blocker, refill_count
from .runtime_adapters import SandboxRuntimeAdapter
from .runtime_profile import DEFAULT_SANDBOX_RUNTIME_LIMITS
from .warm_pool import claim_nonce_hash, RuntimeClaim, RuntimeState, reconcile_runtime_ids, runtime_container_name, warm_pool_service


SCRATCH_ADMISSION_TIMEOUT_SECONDS = 5.0
FILES_CLAIM_ADMISSION_TIMEOUT_SECONDS = 5.0


def _utc_now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _is_recent_capacity_sample(raw_timestamp: object, *, now_timestamp: float, max_age_seconds: float = 300.0) -> bool:
    """Accept only finite, non-future samples inside the feedback window."""
    try:
        timestamp = float(raw_timestamp or 0)
    except (TypeError, ValueError):
        return False
    return 0 < timestamp <= now_timestamp and now_timestamp - timestamp <= max_age_seconds


def refill_deficit(
    *,
    target: int,
    ready_count: int,
    creating_count: int,
    total_count: int | None = None,
    total_max: int | None = None,
) -> int:
    """Count work needed without exceeding the host-wide Runtime cap."""
    return refill_count(
        target=target,
        ready_count=ready_count,
        creating_count=creating_count,
        total_count=total_count,
        total_max=total_max,
    )


def ready_state_after_kernel_check(current_state: str) -> str:
    """Both L0 and cached-image L1 creation paths become claimable after health."""
    return RuntimeState.READY_UNBOUND if current_state in {"creating", "created"} else current_state


KERNEL_READY_TIMEOUT_SECONDS = 30.0
KERNEL_READY_POLL_INTERVAL_SECONDS = 1.0


@dataclass(frozen=True, slots=True)
class KernelReadinessResult:
    """Outcome of the bounded guest health-probe window."""

    ready: bool
    failure_reason: str | None = None

    def __bool__(self) -> bool:
        return self.ready


async def wait_for_kernel_ready(
    adapter: SandboxRuntimeAdapter,
    external_runtime_id: str,
    *,
    timeout_seconds: float = KERNEL_READY_TIMEOUT_SECONDS,
    poll_interval_seconds: float = KERNEL_READY_POLL_INTERVAL_SECONDS,
) -> KernelReadinessResult:
    """Poll the guest health protocol while a newly started runtime boots.

    ``docker start`` only means that the container process has been launched;
    the runtime's Python kernel can take several seconds to initialize.  A
    transient non-zero health probe (or a short-lived Docker exec error) is
    therefore a not-ready result, not a reason to destroy the slot immediately.
    The deadline bounds the total wait so a genuinely broken image still gets
    failed and reconciled.
    """
    timeout = max(0.0, float(timeout_seconds))
    if timeout == 0.0:
        return KernelReadinessResult(False, "kernel readiness timeout after 0 seconds")
    poll_interval = max(0.0, float(poll_interval_seconds))
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    attempts = 0
    last_error: Exception | None = None
    while True:
        remaining = deadline - loop.time()
        if remaining <= 0.0:
            break
        attempts += 1
        try:
            if await asyncio.wait_for(
                adapter.kernel_ready(external_runtime_id), timeout=remaining
            ):
                return KernelReadinessResult(True)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            # During guest boot Docker may report a failed exec or a missing
            # interpreter.  Keep probing until the bounded startup deadline.
            last_error = error
        remaining = deadline - loop.time()
        if remaining <= 0.0:
            break
        await asyncio.sleep(min(poll_interval, remaining))
    if last_error is not None:
        reason = f"{type(last_error).__name__}: {last_error}".strip()
    else:
        reason = f"kernel health probe timed out after {timeout:.1f}s ({attempts} attempts)"
    return KernelReadinessResult(False, reason[:500])


def auth_lifecycle_allows_execution(
    *,
    lease: SandboxLeaseModel,
    auth_session: SessionModel | None,
    user: UserModel | None,
    scope_generation: int,
    scope_workspace_id: str | None = None,
    now: datetime,
) -> bool:
    """Keep a claimed runtime fail-closed across the auth lifecycle.

    Reconciliation eventually destroys runtimes after logout/revocation, but a
    command can arrive in the small window before that sweep.  The execution
    path therefore repeats the authoritative lease/session/user checks rather
    than trusting a previously issued ticket or a stale runtime assignment.
    """
    return bool(
        auth_session is not None
        and user is not None
        and auth_session.user_id == lease.user_id
        and auth_session.workspace_id == lease.workspace_id
        and (scope_workspace_id is None or auth_session.workspace_id == scope_workspace_id)
        and lease.expires_at > now
        and auth_session.revoked_at is None
        and auth_session.expires_at > now
        and auth_session.authorization_version == user.authorization_version
        and auth_session.authorization_version == scope_generation
        and user.status == "active"
        and user.deleted_at is None
    )


def runtime_control_allows(
    *,
    scope: SandboxScope,
    lease: SandboxLeaseModel,
    runtime: SandboxRuntimeInstanceModel,
    expected_generation: int | None = None,
    now: datetime,
) -> bool:
    """Bind reset/interrupt to the caller's current lease and runtime row."""
    return bool(
        lease.user_id == scope.owner_user_id
        and lease.auth_session_id == scope.auth_session_id
        and lease.workspace_id == scope.workspace_id
        and lease.state == "active"
        and lease.expires_at > now
        and lease.runtime_instance_id == runtime.id
        and lease.environment_id == runtime.environment_id
        and lease.generation == runtime.generation
        and (expected_generation is None or runtime.generation == expected_generation)
        and runtime.state == RuntimeState.ASSIGNED
    )


@dataclass(frozen=True)
class ReconcileActions:
    mark_missing_failed: set[str]
    destroy_orphans: set[str]


def reconcile_actions(*, database_ids: set[str], docker_ids: set[str]) -> ReconcileActions:
    plan = reconcile_runtime_ids(database_ids=database_ids, docker_ids=docker_ids, now=_utc_now())
    return ReconcileActions(
        mark_missing_failed=plan.missing_database_ids,
        destroy_orphans=plan.orphan_docker_ids,
    )


class WarmPoolManager:
    """Create clean slots, lease them atomically, then destroy and replenish them.

    The manager never "cleans" an assigned container for reuse.  A destroy failure
    leaves the row in FAILED and reconciliation keeps retrying Docker cleanup.
    """

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        docker: SandboxRuntimeAdapter,
        resource_profile_id: str,
        ready_target: int,
        adaptive_policy: AdaptivePoolPolicy | None = None,
        fault_injector: SandboxFaultInjector | None = None,
        adaptive_state_store: object | None = None,
        metrics_store: object | None = None,
        require_host_lock: bool = False,
    ) -> None:
        self._session_factory = session_factory
        self._docker = docker
        self._runtime_kind = str(getattr(docker, "runtime_kind", "docker"))
        self._resource_profile_id = resource_profile_id
        self._ready_target = ready_target
        self._adaptive_policy = adaptive_policy
        self._faults = fault_injector or SandboxFaultInjector.from_env()
        self._adaptive_state_store = adaptive_state_store
        self._metrics_store = metrics_store
        # Docker-backed managers in a shared host must fail closed when the
        # deployment forgot to mount the cross-Compose lock.  The default is
        # intentionally false so deterministic in-process/local adapters can
        # still be used without a host filesystem dependency.
        self._require_host_lock = require_host_lock
        self._requested_target: int | None = None
        self._requested_target_expires_at: float | None = None
        self._host_budget_blocked_count = 0
        self._execution_semaphore = asyncio.Semaphore(
            max(1, int(settings.NLP_AGENT_SANDBOX_EXECUTION_CONCURRENCY_MAX))
        )
        self._last_metrics_sample_at = 0.0
        from server.storage.files_mounts import StorageMountRegistry
        self._files_mounts = StorageMountRegistry(session_factory)
        self._files_claim_lock = asyncio.Lock()

    @staticmethod
    def _trace(name: str, **payload: object) -> None:
        try:
            from core.observability.runtime import global_telemetry

            global_telemetry.event(name, payload=payload)
        except Exception:
            # Observability must not make the Docker control plane fail open or
            # fail closed when its optional writer is unavailable.
            return

    def recommended_ready_target(
        self,
        *,
        arrival_rate_per_min: float,
        refill_p95_s: float,
        unassigned_lease_count: int = 0,
    ) -> int:
        if self._adaptive_policy is None:
            return self._ready_target
        return self._adaptive_policy.target_for(
            arrival_rate_per_min=arrival_rate_per_min,
            refill_p95_s=refill_p95_s,
            unassigned_lease_count=unassigned_lease_count,
        )

    async def _effective_ready_target(self) -> int:
        if self._requested_target is not None:
            if self._requested_target_expires_at is None or time.time() < self._requested_target_expires_at:
                return self._requested_target
            self._requested_target = None
            self._requested_target_expires_at = None
        arrival_rate = settings.NLP_AGENT_SANDBOX_ARRIVAL_RATE_PER_MIN
        refill_p95 = settings.NLP_AGENT_SANDBOX_REFILL_P95_S
        unassigned_lease_count = 0
        recent = getattr(self._metrics_store, "recent", None)
        latest = getattr(self._metrics_store, "latest", None)
        sample_window: list[dict[str, object]] = []
        if recent is not None and self._adaptive_policy is not None:
            try:
                recent_samples = await recent(limit=12)
                # Redis/network latency means samples are often timestamped
                # while the query is in flight. Capture the cutoff after the
                # query completes, otherwise valid fresh samples can look like
                # future data and collapse the adaptive target to its minimum.
                now_timestamp = datetime.now(UTC).timestamp()
                for sample in recent_samples:
                    if not isinstance(sample, dict):
                        continue
                    if _is_recent_capacity_sample(
                        sample.get("timestamp"), now_timestamp=now_timestamp
                    ):
                        sample_window.append(sample)
                if sample_window:
                    desired = self._adaptive_policy.target_for_samples(
                        sample_window,
                        fallback_arrival_rate_per_min=arrival_rate,
                        fallback_refill_p95_s=refill_p95,
                    )
                else:
                    self._trace("sandbox.manager.metrics.stale")
                    desired = self.recommended_ready_target(
                        arrival_rate_per_min=arrival_rate,
                        refill_p95_s=refill_p95,
                        unassigned_lease_count=unassigned_lease_count,
                    )
            except Exception as error:
                self._trace("sandbox.manager.metrics.unavailable", error=type(error).__name__)
                desired = self.recommended_ready_target(
                    arrival_rate_per_min=arrival_rate,
                    refill_p95_s=refill_p95,
                    unassigned_lease_count=unassigned_lease_count,
                )
        elif latest is not None:
            try:
                sample = await latest()
                if sample:
                    now_timestamp = datetime.now(UTC).timestamp()
                    if _is_recent_capacity_sample(
                        sample.get("timestamp"), now_timestamp=now_timestamp
                    ):
                        arrival_rate = max(0.0, float(sample.get("arrival_rate_per_min", arrival_rate)))
                        refill_p95 = max(0.0, float(sample.get("refill_p95_s", refill_p95)))
                        unassigned_lease_count = max(0, int(sample.get("unassigned_count", 0) or 0))
                    else:
                        self._trace("sandbox.manager.metrics.stale")
            except Exception as error:
                self._trace("sandbox.manager.metrics.unavailable", error=type(error).__name__)
            desired = self.recommended_ready_target(
                arrival_rate_per_min=arrival_rate,
                refill_p95_s=refill_p95,
                unassigned_lease_count=unassigned_lease_count,
            )
        else:
            desired = self.recommended_ready_target(
                arrival_rate_per_min=arrival_rate,
                refill_p95_s=refill_p95,
                unassigned_lease_count=unassigned_lease_count,
            )
        if self._adaptive_policy is None or self._adaptive_state_store is None:
            return desired
        load = getattr(self._adaptive_state_store, "load", None)
        save = getattr(self._adaptive_state_store, "save", None)
        if load is None or save is None:
            return desired
        try:
            current, scaled_at = await load()
        except Exception as error:
            # Redis is an optimization input, never a reason to stop the
            # control plane.  Fall back to the deterministic target until the
            # next reconciliation can read state again.
            self._trace("sandbox.manager.adaptive_state.unavailable", error=type(error).__name__)
            return desired
        current = self._ready_target if current is None else current
        last = datetime.fromtimestamp(scaled_at, UTC) if scaled_at is not None else None
        now = datetime.now(UTC)
        if self._adaptive_policy.should_scale(
            current_target=current,
            desired_target=desired,
            last_scaled_at=last,
            now=now,
        ):
            try:
                await save(target=desired, scaled_at=now.timestamp())
            except Exception as error:
                self._trace("sandbox.manager.adaptive_state.save_failed", error=type(error).__name__)
                return desired
            return desired
        return current

    async def request_target(self, target: int, *, ttl_seconds: int | float | None = None) -> None:
        if target < 0:
            raise ValueError("pool target must be non-negative")
        upper = (
            self._adaptive_policy.ready_max
            if self._adaptive_policy is not None
            else max(self._ready_target, settings.NLP_AGENT_SANDBOX_WARM_POOL_READY_MAX)
        )
        ttl = settings.NLP_AGENT_SANDBOX_PREWARM_TARGET_TTL_S if ttl_seconds is None else float(ttl_seconds)
        if ttl <= 0:
            raise ValueError("prewarm target TTL must be positive")
        self._requested_target = min(target, upper)
        self._requested_target_expires_at = time.time() + ttl

    async def refill(self) -> int:
        if self._require_host_lock and not settings.NLP_AGENT_SANDBOX_HOST_LOCK_FILE.strip():
            raise RuntimeError(
                "Sandbox Manager host capacity lock is required for Docker-backed refills"
            )
        # Keep this scope around both the database reservation and every
        # Docker create.  A second Compose project cannot observe the same
        # host count and reserve capacity until provisioning has completed.
        async with host_budget_lock(settings.NLP_AGENT_SANDBOX_HOST_LOCK_FILE):
            return await self._refill_locked()

    async def _refill_locked(self) -> int:
        """Reserve and provision the deficit while the host lock is held.

        Docker runs outside every database transaction, but remains inside the
        caller's shared host-budget lock.  The per-profile MySQL advisory lock
        is released before Docker I/O; the host lock is deliberately not.
        """
        if os.getenv("SANDBOX_ENABLE_FILES_BRIDGE", "false").lower() == "true":
            await self._retire_unbound_runtimes()
            return 0
        self._trace("sandbox.manager.refill.started", profile=self._resource_profile_id)
        lock_name = f"nova.sandbox.pool.{self._resource_profile_id}"
        reserved_runtime_ids: list[str] = []
        async with self._session_factory() as lock_session:
            acquired = await lock_session.scalar(text("SELECT GET_LOCK(:name, 0)"), {"name": lock_name})
            if not acquired:
                return 0
            try:
                # Reserve rows on the advisory-lock connection before Docker
                # I/O.  Releasing the lock before provisioning avoids asking
                # a one-connection MySQL pool for a second connection.
                await self._fail_stale_provisioning(lock_session)
                counts = await self._counts(lock_session)
                target = await self._effective_ready_target()
                deficit = refill_deficit(
                    target=target,
                    ready_count=counts.ready_count,
                    creating_count=counts.creating_count,
                    total_count=counts.total_count,
                    total_max=settings.NLP_AGENT_SANDBOX_RUNTIME_TOTAL_MAX,
                )
                for _ in range(deficit):
                    if not await self._host_allows_create(
                        total_count=counts.total_count + len(reserved_runtime_ids),
                        reserved_count=len(reserved_runtime_ids),
                    ):
                        self._trace(
                            "sandbox.manager.capacity.host_guard",
                            total_count=counts.total_count + len(reserved_runtime_ids),
                        )
                        self._host_budget_blocked_count += 1
                        break
                    runtime_id = str(uuid4())
                    lock_session.add(
                        SandboxRuntimeInstanceModel(
                            id=runtime_id,
                            runtime_kind=self._runtime_kind,
                            image_digest=self._docker.image_digest,
                            resource_profile_id=self._resource_profile_id,
                            state="creating",
                        )
                    )
                    reserved_runtime_ids.append(runtime_id)
                await lock_session.commit()
            finally:
                await lock_session.execute(text("SELECT RELEASE_LOCK(:name)"), {"name": lock_name})
        for runtime_id in reserved_runtime_ids:
            await self._create_one(runtime_id=runtime_id)
        self._trace(
            "sandbox.manager.refill.completed",
            profile=self._resource_profile_id,
            created=len(reserved_runtime_ids),
        )
        return len(reserved_runtime_ids)

    async def _retire_unbound_runtimes(self) -> int:
        """Bridge containers cannot consume unscoped warm slots."""
        async with self._session_factory.begin() as session:
            rows = list((await session.scalars(select(SandboxRuntimeInstanceModel).where(
                SandboxRuntimeInstanceModel.resource_profile_id == self._resource_profile_id,
                SandboxRuntimeInstanceModel.state == RuntimeState.READY_UNBOUND,
                SandboxRuntimeInstanceModel.environment_id.is_(None),
            ).with_for_update())).all())
            for runtime in rows:
                runtime.state = RuntimeState.DRAINING
                runtime.failure_reason = "files_bridge.replaced_unbound_pool"
        await self._retry_draining_runtimes()
        return len(rows)

    async def _host_resources(self) -> dict[str, float | None] | None:
        probe = getattr(self._docker, "host_resources", None)
        if probe is None:
            return None
        result = probe()
        if asyncio.iscoroutine(result):
            result = await result
        return result if isinstance(result, dict) else None

    async def _host_runtime_count(self) -> int | None:
        probe = getattr(self._docker, "host_managed_runtime_count", None)
        if probe is None:
            return None
        result = probe()
        if asyncio.iscoroutine(result):
            result = await result
        try:
            return max(0, int(result))
        except (TypeError, ValueError):
            return None

    async def _host_allows_create(self, *, total_count: int, reserved_count: int = 0) -> bool:
        return await self._host_capacity_blocker(total_count=total_count, reserved_count=reserved_count) is None

    async def _host_capacity_blocker(
        self, *, total_count: int, reserved_count: int = 0
    ) -> tuple[str, float, float] | None:
        runtime_memory_mb = getattr(self._docker, "memory_limit_mb", DEFAULT_SANDBOX_RUNTIME_LIMITS.memory_mb)
        if isinstance(runtime_memory_mb, bool) or not isinstance(runtime_memory_mb, (int, float)) or not math.isfinite(runtime_memory_mb) or runtime_memory_mb <= 0:
            raise ValueError("sandbox runtime memory budget must be finite and positive")
        # Rows reserved earlier in this refill have not reached Docker yet;
        # their memory is not reflected in MemAvailable. Budget all of them.
        required_new_memory_mb = runtime_memory_mb * (max(0, reserved_count) + 1)
        host_runtime_count = await self._host_runtime_count()
        host_total_max = max(0, int(settings.NLP_AGENT_SANDBOX_HOST_RUNTIME_TOTAL_MAX))
        effective_total_count = total_count
        if host_runtime_count is not None:
            effective_total_count = max(effective_total_count, host_runtime_count + reserved_count)
        resources = await self._host_resources() or {}
        available_memory = resources.get("available_memory_mb")
        disk_free = resources.get("disk_free_gb")
        total_max = host_total_max if host_runtime_count is not None else settings.NLP_AGENT_SANDBOX_RUNTIME_TOTAL_MAX
        return host_capacity_blocker(
            total_count=effective_total_count,
            total_max=total_max,
            available_memory_mb=float(available_memory) if available_memory is not None else None,
            memory_reserve_mb=settings.NLP_AGENT_SANDBOX_HOST_MEMORY_RESERVE_MB,
            runtime_memory_mb=required_new_memory_mb,
            disk_free_gb=float(disk_free) if disk_free is not None else None,
            disk_reserve_gb=settings.NLP_AGENT_SANDBOX_HOST_DISK_RESERVE_GB,
        )

    async def capacity_snapshot(self) -> dict[str, object]:
        """Management-plane capacity data for dashboards and alert thresholds."""
        async with self._session_factory() as session:
            counts = await self._counts(session)
        target = await self._effective_ready_target()
        host_runtime_count: int | None = None
        try:
            host_runtime_count = await self._host_runtime_count()
        except Exception as error:
            self._trace("sandbox.manager.host_count.unavailable", error=type(error).__name__)
        snapshot: dict[str, object] = {
            "resource_profile": self._resource_profile_id,
            "ready": counts.ready_count,
            "creating": counts.creating_count,
            "target": target,
            "deficit": refill_deficit(
                target=target,
                ready_count=counts.ready_count,
                creating_count=counts.creating_count,
                total_count=counts.total_count,
                total_max=settings.NLP_AGENT_SANDBOX_RUNTIME_TOTAL_MAX,
            ),
            "assigned": counts.assigned_count,
            "total": counts.total_count,
            "total_max": settings.NLP_AGENT_SANDBOX_RUNTIME_TOTAL_MAX,
            "execution_limit": max(1, int(settings.NLP_AGENT_SANDBOX_EXECUTION_CONCURRENCY_MAX)),
            # Report the target actually selected after reading the durable
            # metrics/cooldown state, not the static environment estimate.
            "adaptive_target": target,
            "target_source": "manual" if self._requested_target is not None else "adaptive",
            "manual_target_expires_at": self._requested_target_expires_at,
            "host_total": host_runtime_count,
            "host_total_max": settings.NLP_AGENT_SANDBOX_HOST_RUNTIME_TOTAL_MAX,
            "host_available": (
                max(0, settings.NLP_AGENT_SANDBOX_HOST_RUNTIME_TOTAL_MAX - host_runtime_count)
                if host_runtime_count is not None else None
            ),
            "host_budget_blocked_count": self._host_budget_blocked_count,
        }
        resources = await self._host_resources()
        if resources is not None:
            snapshot["host"] = resources
        return snapshot

    async def claim(self, scope: SandboxScope, *, lease_id: str) -> RuntimeClaim | None:
        self._trace("sandbox.manager.claim.started", lease_id=lease_id)
        if os.getenv("SANDBOX_ENABLE_FILES_BRIDGE", "false").lower() == "true":
            return await self._claim_files_runtime(scope, lease_id=lease_id)
        claim = await self._claim_once(scope, lease_id=lease_id)
        if claim is None:
            await self.refill()
            claim = await self._claim_once(scope, lease_id=lease_id)
        if claim is None:
            self._trace("sandbox.manager.claim.warming", lease_id=lease_id)
            async with self._session_factory() as session:
                counts = await self._counts(session)
            if not counts.ready_count and not counts.creating_count:
                await self._require_claim_capacity(counts.total_count)
            return None
        external_id = claim.runtime.external_runtime_id
        if external_id and await self._docker.kernel_ready(external_id):
            self._trace("sandbox.manager.claim.completed", lease_id=lease_id, runtime_id=str(claim.runtime.id))
            return claim
        await self.destroy_runtime(claim.runtime.id, reason="kernel.not.ready")
        return None

    async def _require_claim_capacity(self, total_count: int) -> None:
        pool_max = settings.NLP_AGENT_SANDBOX_RUNTIME_TOTAL_MAX
        if total_count >= pool_max:
            blocker = "sandbox_pool_runtime_limit", total_count, pool_max
        else:
            blocker = await self._host_capacity_blocker(total_count=total_count)
        if blocker is not None:
            code, actual, threshold = blocker
            self._trace("sandbox.manager.claim.capacity_blocked", code=code, actual=actual, threshold=threshold)
            raise SandboxCapacityError(code, actual=actual, threshold=threshold)

    async def _files_claim_context(self, session, scope, lease_id):
        lease = await session.get(SandboxLeaseModel, lease_id, with_for_update=True)
        if (lease is None or lease.user_id != scope.owner_user_id
            or lease.auth_session_id != scope.auth_session_id
            or lease.workspace_id != scope.workspace_id or lease.state != "active"):
            return None
        auth = await session.get(SessionModel, lease.auth_session_id)
        user = await session.get(UserModel, lease.user_id)
        if not auth_lifecycle_allows_execution(lease=lease, auth_session=auth, user=user,
            scope_generation=scope.generation, scope_workspace_id=scope.workspace_id, now=_utc_now()):
            return None
        environment = await session.get(SandboxEnvironmentModel, lease.environment_id, with_for_update=True)
        if (environment is None or environment.owner_user_id != scope.owner_user_id
            or environment.workspace_id != scope.workspace_id or environment.generation != lease.generation):
            return None
        return lease, environment

    @staticmethod
    def _bind_files_runtime(runtime, lease, environment):
        nonce = str(uuid4())
        runtime.state = RuntimeState.ASSIGNED
        runtime.environment_id = environment.id
        runtime.generation = environment.generation
        runtime.claim_nonce_hash = claim_nonce_hash(nonce)
        runtime.last_heartbeat_at = _utc_now()
        environment.active_runtime_id = runtime.id
        lease.runtime_instance_id = runtime.id
        return RuntimeClaim(runtime=runtime, nonce=nonce)

    async def _claim_files_runtime(self, scope, *, lease_id):
        if self._require_host_lock and not settings.NLP_AGENT_SANDBOX_HOST_LOCK_FILE.strip():
            raise RuntimeError("Sandbox Manager host capacity lock is required for files bridge")
        # Serializes provisioning with pool refills and orphan reconciliation,
        # including other deployments on this Docker host.
        async with AsyncExitStack() as admission:
            try:
                async with asyncio.timeout(FILES_CLAIM_ADMISSION_TIMEOUT_SECONDS):
                    await admission.enter_async_context(host_budget_lock(settings.NLP_AGENT_SANDBOX_HOST_LOCK_FILE))
                    await admission.enter_async_context(self._files_claim_lock)
            except TimeoutError as error:
                code = "sandbox_host_admission_busy"
                self._trace("sandbox.manager.claim.capacity_blocked", code=code)
                raise SandboxCapacityError(code, actual=None, threshold=FILES_CLAIM_ADMISSION_TIMEOUT_SECONDS) from error
            return await self._claim_files_runtime_admitted(scope, lease_id=lease_id)

    async def _claim_files_runtime_admitted(self, scope: SandboxScope, *, lease_id: str) -> RuntimeClaim | None:
        existing = None
        async with self._session_factory.begin() as session:
            context = await self._files_claim_context(session, scope, lease_id)
            if context is None:
                return None
            lease, environment = context
            environment_id = environment.id
            if environment.active_runtime_id:
                existing = await session.get(SandboxRuntimeInstanceModel,
                    environment.active_runtime_id, with_for_update=True)
                if (existing is None or existing.state != RuntimeState.ASSIGNED
                    or existing.environment_id != environment.id
                    or existing.generation != environment.generation):
                    existing = None
        if existing is not None:
            check_mount = getattr(self._docker, "files_mount_matches", None)
            mount_path = self._files_mounts.path_for(scope.owner_user_id, scope.workspace_id)
            mount_matches = (existing.external_runtime_id
                and self._files_mounts.owns(scope.owner_user_id, scope.workspace_id)
                and check_mount is not None and await check_mount(existing.external_runtime_id, mount_path))
            if mount_matches and await self._docker.healthy(existing.external_runtime_id):
                async with self._session_factory.begin() as session:
                    context = await self._files_claim_context(session, scope, lease_id)
                    runtime = await session.get(SandboxRuntimeInstanceModel, existing.id, with_for_update=True)
                    if (context is not None and runtime is not None
                        and runtime.state == RuntimeState.ASSIGNED
                        and context[1].active_runtime_id == runtime.id
                        and runtime.generation == context[1].generation):
                        return self._bind_files_runtime(runtime, *context)
                return None
            reason = "docker.container.stopped" if mount_matches else "files_bridge.mount.changed"
            await self.destroy_runtime(existing.id, reason=reason, refill=False)
        await self._retire_unbound_runtimes()
        async with self._session_factory.begin() as session:
            counts = await self._counts(session)
        if (
            counts.total_count >= settings.NLP_AGENT_SANDBOX_RUNTIME_TOTAL_MAX
            and await self._reclaim_idle_files_runtime(exclude_environment_id=environment_id)
        ):
            async with self._session_factory.begin() as session:
                counts = await self._counts(session)
        await self._require_claim_capacity(counts.total_count)
        try:
            mount_path = await self._files_mounts.ensure(scope.owner_user_id, scope.workspace_id)
        except (OSError, RuntimeError) as error:
            self._trace("sandbox.manager.claim.files_bridge.mount_failed", error=type(error).__name__)
            raise SandboxStartupError("sandbox_files_mount_failed") from error
        create_options = {}
        if os.getenv("SANDBOX_FILES_BRIDGE_WRITABLE", "false").lower() == "true":
            from server.storage.bridge_writes import BridgeWrites
            create_options["files_max_bytes"] = await BridgeWrites(
                scope.owner_user_id, scope.workspace_id, self._session_factory).max_file_bytes()
        runtime_id = str(uuid4())
        async with self._session_factory.begin() as session:
            session.add(SandboxRuntimeInstanceModel(id=runtime_id,
                runtime_kind=self._runtime_kind, image_digest=self._docker.image_digest,
                resource_profile_id=self._resource_profile_id, environment_id=environment_id, state="creating"))
        await self._create_one(runtime_id=runtime_id, files_mount=mount_path, **create_options)
        async with self._session_factory.begin() as session:
            context = await self._files_claim_context(session, scope, lease_id)
            runtime = await session.get(SandboxRuntimeInstanceModel, runtime_id, with_for_update=True)
            if (context is not None and runtime is not None
                and runtime.state == "creating" and runtime.external_runtime_id):
                lease, environment = context
                return self._bind_files_runtime(runtime, lease, environment)
            external_id = None if runtime is None else runtime.external_runtime_id
            startup_failed = runtime is not None and runtime.state == RuntimeState.FAILED
            if runtime is not None:
                runtime.state = RuntimeState.DRAINING
                if not startup_failed:
                    runtime.failure_reason = "files_bridge.claim.invalidated"
        if external_id:
            try:
                await self._docker.destroy(external_id)
            except Exception:
                # Reconciliation retries DRAINING rows.
                if startup_failed:
                    raise SandboxStartupError("sandbox_kernel_start_failed") from None
                return None
        async with self._session_factory.begin() as session:
            runtime = await session.get(SandboxRuntimeInstanceModel, runtime_id, with_for_update=True)
            if runtime is not None:
                runtime.state = RuntimeState.DESTROYED
        if startup_failed:
            self._trace("sandbox.manager.claim.kernel_start_failed", runtime_id=runtime_id)
            raise SandboxStartupError("sandbox_kernel_start_failed")
        return None

    async def _reclaim_idle_files_runtime(self, *, exclude_environment_id: str) -> bool:
        """Fence one idle kernel while the caller holds the provisioning locks."""
        idle_seconds = settings.NLP_AGENT_SANDBOX_FILES_IDLE_RECLAIM_S
        if idle_seconds is None:
            idle_seconds = 300 if settings.NLP_AGENT_DEPLOYMENT_ENV == "test" else 0
        if idle_seconds <= 0:
            return False
        # Keep the idle window longer than any admitted execution. Check the
        # audit rows as well for pending commands and kernels started before
        # the Manager recorded activity on execution.
        cutoff = _utc_now() - timedelta(seconds=max(120, idle_seconds))
        runtime = SandboxRuntimeInstanceModel
        execution = SandboxExecutionModel
        last_activity = func.coalesce(runtime.last_heartbeat_at, runtime.created_at)
        recent_command = exists(select(execution.id).where(
            execution.environment_id == runtime.environment_id,
            execution.runtime_instance_id == runtime.id,
            func.coalesce(execution.completed_at, execution.started_at, execution.created_at) >= cutoff,
        ))
        async with self._session_factory.begin() as session:
            candidate = await session.scalar(
                select(runtime).where(
                    runtime.resource_profile_id == self._resource_profile_id,
                    runtime.state == RuntimeState.ASSIGNED,
                    runtime.environment_id != exclude_environment_id,
                    last_activity < cutoff,
                    ~recent_command,
                ).order_by(last_activity, runtime.id).limit(1).with_for_update(skip_locked=True)
            )
            if candidate is None:
                return False
            # Execute takes the same row lock before entering Docker. Once
            # DRAINING is committed, existing tickets cannot start a command.
            candidate.state = RuntimeState.DRAINING
            candidate.claim_nonce_hash = None
            candidate.failure_reason = "runtime.idle.reclaimed"
            runtime_id, external_id = candidate.id, candidate.external_runtime_id
        return await self._destroy_draining_runtime(runtime_id, external_id, reason="runtime.idle.reclaimed")

    async def _claim_once(self, scope: SandboxScope, *, lease_id: str) -> RuntimeClaim | None:
        async with self._session_factory.begin() as session:
            lease = await session.get(SandboxLeaseModel, lease_id, with_for_update=True)
            if (
                lease is None
                or lease.user_id != scope.owner_user_id
                or lease.auth_session_id != scope.auth_session_id
                or lease.workspace_id != scope.workspace_id
                or lease.state != "active"
                or lease.expires_at <= _utc_now()
            ):
                return None
            auth_session = await session.get(SessionModel, lease.auth_session_id)
            user = await session.get(UserModel, lease.user_id)
            if not auth_lifecycle_allows_execution(
                lease=lease,
                auth_session=auth_session,
                user=user,
                scope_generation=scope.generation,
                scope_workspace_id=scope.workspace_id,
                now=_utc_now(),
            ):
                return None
            environment = await session.get(SandboxEnvironmentModel, lease.environment_id)
            if environment is None or lease.generation != environment.generation:
                return None
            claim = await warm_pool_service.claim(session, scope, lease_id=lease_id)
            if claim is not None:
                lease.runtime_instance_id = claim.runtime.id
            return claim

    async def destroy_runtime(self, runtime_id: str, *, reason: str, refill: bool = True) -> None:
        self._trace("sandbox.manager.destroy.started", runtime_id=runtime_id, reason=reason)
        async with self._session_factory.begin() as session:
            runtime = await warm_pool_service.mark_draining(session, runtime_id)
            if runtime is None:
                return
            external_id = runtime.external_runtime_id
        if not await self._destroy_draining_runtime(runtime_id, external_id, reason=reason):
            return
        # Refill can take the shared host lock, so claims and resets which
        # already hold it arrange their own refill.
        if refill:
            await self.refill()

    async def _destroy_draining_runtime(self, runtime_id: str, external_id: str | None, *, reason: str) -> bool:
        if external_id:
            try:
                self._faults.fail_if_configured("docker.destroy")
                await self._docker.destroy(external_id)
            except Exception as error:
                async with self._session_factory.begin() as session:
                    runtime = await session.get(SandboxRuntimeInstanceModel, runtime_id, with_for_update=True)
                    if runtime is not None:
                        runtime.failure_reason = f"destroy.retry: {error}"[:500]
                return False
        async with self._session_factory.begin() as session:
            runtime = await session.scalar(
                select(SandboxRuntimeInstanceModel)
                .where(SandboxRuntimeInstanceModel.id == runtime_id)
                .with_for_update()
            )
            if runtime is not None:
                runtime.failure_reason = reason
            await warm_pool_service.mark_destroyed(session, runtime_id)
        self._trace("sandbox.manager.destroy.completed", runtime_id=runtime_id, reason=reason)
        return True

    async def reset_runtime(
        self,
        scope: SandboxScope,
        *,
        lease_id: str,
        runtime_id: str,
        generation: int | None = None,
        trace_id: str | None = None,
        span_id: str | None = None,
    ) -> None:
        """Fence every existing ticket before destroying the user's runtime."""
        self._trace("sandbox.manager.reset.started", runtime_id=runtime_id, trace_id=trace_id, span_id=span_id)
        async with self._session_factory.begin() as session:
            runtime = await session.get(SandboxRuntimeInstanceModel, runtime_id, with_for_update=True)
            lease = await session.get(SandboxLeaseModel, lease_id, with_for_update=True)
            auth_session = None if lease is None else await session.get(SessionModel, lease.auth_session_id)
            user = None if lease is None else await session.get(UserModel, lease.user_id)
            if runtime is None:
                raise LookupError("sandbox runtime does not exist")
            if lease is None or not runtime_control_allows(
                scope=scope,
                lease=lease,
                runtime=runtime,
                expected_generation=generation,
                now=_utc_now(),
            ) or not auth_lifecycle_allows_execution(
                lease=lease,
                auth_session=auth_session,
                user=user,
                scope_generation=scope.generation,
                scope_workspace_id=scope.workspace_id,
                now=_utc_now(),
            ):
                raise PermissionError("sandbox reset is not authorized for this lease")
            if runtime.environment_id is None:
                raise LookupError("sandbox runtime has no environment")
            environment = await session.get(SandboxEnvironmentModel, runtime.environment_id, with_for_update=True)
            if environment is not None:
                environment.generation += 1
                leases = list(
                    (
                        await session.scalars(
                            select(SandboxLeaseModel)
                            .where(
                                SandboxLeaseModel.environment_id == environment.id,
                                SandboxLeaseModel.state == "active",
                            )
                            .with_for_update()
                        )
                    ).all()
                )
                for lease in leases:
                    # Rebind active leases to the new environment fence while
                    # clearing the destroyed runtime assignment. Old tickets
                    # still carry the previous runtime generation and fail.
                    lease.generation = environment.generation
                    lease.runtime_instance_id = None
                # Clear the authoritative pointer before the Docker destroy
                # transaction.  A concurrent claim can therefore not reuse
                # the old assigned runtime during the reset hand-off.
                environment.active_runtime_id = None
        await self.destroy_runtime(runtime_id, reason="user.restart", refill=False)
        self._trace("sandbox.manager.reset.completed", runtime_id=runtime_id, trace_id=trace_id, span_id=span_id)

    def classroom_execution_slot(self):
        return self._execution_semaphore

    async def refill_classroom_pool(self):
        from server.infrastructure.mysql.models import SandboxTaskModel
        async with host_budget_lock(settings.NLP_AGENT_SANDBOX_HOST_LOCK_FILE):
            warm = await self._docker.classroom_warm_names()
            for name in list(warm):
                if not await self._docker.healthy(name):
                    await self._docker.remove_classroom_runtime(name)
                    warm.remove(name)
            target = 0 if settings.NLP_AGENT_SANDBOX_CLASSROOM_DRAIN_ONLY else settings.NLP_AGENT_SANDBOX_CLASSROOM_WARM_TARGET
            for name in warm[target:]:
                await self._docker.remove_classroom_runtime(name)
            if len(warm) >= target:
                return
            async with self._session_factory() as session:
                if await session.scalar(select(SandboxTaskModel.id).where(
                    SandboxTaskModel.status.in_(("queued", "preparing"))).limit(1)):
                    return
                counts = await self._counts(session)
            if counts.total_count >= settings.NLP_AGENT_SANDBOX_RUNTIME_TOTAL_MAX or await self._host_capacity_blocker(total_count=counts.total_count):
                return
            reservation = await self._docker.create_classroom_runtime(
                name=f"nova-warm-class-{settings.NLP_AGENT_SANDBOX_NAMESPACE.strip()}-{uuid4().hex}")
            await self._docker.start_l1(reservation)

    async def prepare_classroom_runtime(self, name: str) -> str | None:
        """Register an unused container with Docker before releasing shared admission."""
        if self._require_host_lock and not settings.NLP_AGENT_SANDBOX_HOST_LOCK_FILE.strip():
            raise RuntimeError("Classroom host budget lock is required")
        async with host_budget_lock(settings.NLP_AGENT_SANDBOX_HOST_LOCK_FILE):
            for candidate in await self._docker.classroom_warm_names():
                if await self._docker.healthy(candidate):
                    await self._docker.bind_classroom_runtime(candidate, name)
                    return name
                await self._docker.remove_classroom_runtime(candidate)
            async with self._session_factory() as session:
                counts = await self._counts(session)
            total = counts.total_count
            if total >= settings.NLP_AGENT_SANDBOX_RUNTIME_TOTAL_MAX or await self._host_capacity_blocker(total_count=total):
                return None
            reservation = await self._docker.create_classroom_runtime(name=name)
        await self._docker.start_l1(reservation)
        return reservation

    async def run_scratch(
        self,
        *,
        source: str,
        timeout_seconds: int = 15,
        output_limit_bytes: int = 1_000_000,
        trace_id: str | None = None,
        span_id: str | None = None,
        _file_scope: SandboxScope | None = None,
    ) -> dict[str, object]:
        """Run an isolated model experiment without claiming a user runtime."""
        self._faults.fail_if_configured("docker.scratch")
        self._trace("sandbox.manager.scratch.started", trace_id=trace_id, span_id=span_id)
        try:
            if self._require_host_lock and not settings.NLP_AGENT_SANDBOX_HOST_LOCK_FILE.strip():
                raise RuntimeError("Sandbox Manager host capacity lock is required for scratch execution")
            async with AsyncExitStack() as execution:
                try:
                    async with asyncio.timeout(SCRATCH_ADMISSION_TIMEOUT_SECONDS):
                        await execution.enter_async_context(self._execution_semaphore)
                except TimeoutError as error:
                    raise RuntimeError("Sandbox code capacity is busy; retry after running code finishes.") from error
                options = {}
                if _file_scope is not None:
                    from server.storage.model_tools import authorize_file_context
                    async with self._session_factory() as db:
                        await authorize_file_context(db, {"configurable": dict(
                            thread_id="file-generation", user_id=_file_scope.owner_user_id,
                            workspace_id=_file_scope.workspace_id, auth_session_id=_file_scope.auth_session_id)})
                    options["files_mount"] = await self._files_mounts.ensure(
                        _file_scope.owner_user_id, _file_scope.workspace_id)
                if isinstance(self._docker, DockerRuntimeAdapter):
                    options["reserve"] = self._reserve_scratch
                else:
                    await execution.enter_async_context(self._reserve_scratch())
                result = await self._docker.run_scratch(
                    source=source, timeout_seconds=timeout_seconds, output_limit_bytes=output_limit_bytes, **options,
                )
        except Exception as error:
            self._trace(
                "sandbox.manager.scratch.failed",
                trace_id=trace_id,
                span_id=span_id,
                error=type(error).__name__,
            )
            raise
        self._trace(
            "sandbox.manager.scratch.completed",
            trace_id=trace_id,
            span_id=span_id,
            status=result.get("status"),
        )
        return result

    @asynccontextmanager
    async def _reserve_scratch(self):
        async with AsyncExitStack() as stack:
            try:
                async with asyncio.timeout(SCRATCH_ADMISSION_TIMEOUT_SECONDS):
                    await stack.enter_async_context(host_budget_lock(settings.NLP_AGENT_SANDBOX_HOST_LOCK_FILE))
            except TimeoutError as error:
                raise RuntimeError("Sandbox code capacity is busy; retry after running code finishes.") from error
            async with self._session_factory() as session:
                counts = await self._counts(session)
            if counts.total_count >= settings.NLP_AGENT_SANDBOX_RUNTIME_TOTAL_MAX:
                raise RuntimeError("Sandbox runtime capacity is full; release an environment before retrying.")
            blocker = await self._host_capacity_blocker(total_count=counts.total_count)
            if blocker is not None:
                code, actual, threshold = blocker
                raise SandboxCapacityError(code, actual=actual, threshold=threshold)
            yield

    async def generate_user_file(self, scope: SandboxScope, *, format: str,
                                 content: str, filename: str, request_key: str) -> dict:
        """Fixed generator only. Never expose a mounted arbitrary-code scratch RPC."""
        import os
        import hashlib
        from pathlib import Path
        from server.documents.generation import generation_source
        from server.storage.model_tools import authorize_file_context
        if os.getenv("SANDBOX_ENABLE_FILES_BRIDGE", "false").lower() != "true" or os.getenv("SANDBOX_FILES_BRIDGE_WRITABLE", "false").lower() != "true":
            raise PermissionError("文件桥接写入未启用")
        config = {"configurable": dict(thread_id=request_key, user_id=scope.owner_user_id,
                   workspace_id=scope.workspace_id, auth_session_id=scope.auth_session_id)}
        # Validate the filename before creating any persistent metadata.
        generation_source(format, content, filename)
        from server.storage.generated import purge_expired_staging_files
        await purge_expired_staging_files(self._session_factory,
            owner=scope.owner_user_id, workspace=scope.workspace_id)
        token = hashlib.sha256((request_key + filename + format + content).encode()).hexdigest()[:32]
        generation_key = 'generation:' + token
        filename = f"{Path(filename).stem[:100]}-{token}.{format}"
        from io import BytesIO
        from uuid import uuid4
        from starlette.datastructures import UploadFile
        staging_name = f".生成中-{uuid4().hex}.{format}"
        async with self._session_factory.begin() as db:
            storage = await authorize_file_context(db, config)
            login = await db.get(SessionModel, scope.auth_session_id)
            if login.authorization_version != scope.generation:
                raise PermissionError("文件生成权限版本已变化")
            policy = await storage._effective_policy()
            await storage.quota._lock_global_pool()
            await storage.quota._locked_account()
            from server.storage.generated import completed_generation
            previous = await completed_generation(storage, generation_key)
            if previous is not None:
                receipt = dict(sha256=previous.sha256, size_bytes=previous.size_bytes)
                import json
                return dict(result=dict(status='completed', stdout=json.dumps(receipt)), filename=previous.display_name,
                            staging_id=previous.id, generation_key=generation_key)
            folder = await storage._sibling_named('智能体生成', None, current=True)
            if folder is None:
                folder_data = await storage.create_folder('智能体生成')
                parent_id = folder_data['id']
            else:
                if folder.kind != 'folder':
                    raise ValueError('生成目录名称已被文件占用')
                parent_id = folder.id
            staging_file = await storage.create_file(UploadFile(BytesIO(), filename=staging_name),
                                        parent_id, origin='generation_pending')
        source = generation_source(format, content, staging_name, max_bytes=policy.max_file_bytes, staging=True)
        try:
            result = await self.run_scratch(source=source, timeout_seconds=30,
                                            output_limit_bytes=16_000, _file_scope=scope)
            if result.get('status') != 'completed':
                raise ValueError('文件生成失败；未发布结果')
            async with self._session_factory() as db:
                await authorize_file_context(db, config)
            return dict(result=result, filename=filename, staging_id=staging_file['id'], generation_key=generation_key)
        except BaseException:
            from server.storage.generated import cleanup_staging_file
            await cleanup_staging_file(self._session_factory, scope.owner_user_id,
                                       scope.workspace_id, staging_file['id'])
            raise

    async def interrupt_runtime(
        self,
        scope: SandboxScope,
        *,
        lease_id: str,
        runtime_id: str,
        generation: int | None = None,
        trace_id: str | None = None,
        span_id: str | None = None,
    ) -> None:
        """Interrupt only a runtime owned by this manager's database row."""
        self._trace("sandbox.manager.interrupt.started", runtime_id=runtime_id, trace_id=trace_id, span_id=span_id)
        async with self._session_factory() as session:
            runtime = await session.get(SandboxRuntimeInstanceModel, runtime_id)
            lease = await session.get(SandboxLeaseModel, lease_id)
            auth_session = None if lease is None else await session.get(SessionModel, lease.auth_session_id)
            user = None if lease is None else await session.get(UserModel, lease.user_id)
            if runtime is None:
                raise LookupError("sandbox runtime does not exist")
            if lease is None or not runtime_control_allows(
                scope=scope,
                lease=lease,
                runtime=runtime,
                expected_generation=generation,
                now=_utc_now(),
            ) or not auth_lifecycle_allows_execution(
                lease=lease,
                auth_session=auth_session,
                user=user,
                scope_generation=scope.generation,
                scope_workspace_id=scope.workspace_id,
                now=_utc_now(),
            ):
                raise PermissionError("sandbox interrupt is not authorized for this lease")
            external_id = runtime.external_runtime_id
        if not external_id:
            raise LookupError("sandbox runtime has no Docker container")
        self._faults.fail_if_configured("docker.interrupt")
        await self._docker.interrupt(external_id)
        self._trace("sandbox.manager.interrupt.completed", runtime_id=runtime_id, trace_id=trace_id, span_id=span_id)

    async def _reconcile_containers_locked(self) -> ReconcileActions:
        """Compare only while no shared-host scratch/provisioning owns the lock."""
        async with self._session_factory.begin() as session:
            await self._fail_stale_provisioning(session)
            rows = list(
                (await session.scalars(
                    select(SandboxRuntimeInstanceModel).where(
                        SandboxRuntimeInstanceModel.external_runtime_id.is_not(None),
                        SandboxRuntimeInstanceModel.state.in_(
                            ("creating", "created", RuntimeState.CLAIMING, RuntimeState.READY_UNBOUND,
                             RuntimeState.ASSIGNED, RuntimeState.DRAINING)
                        ),
                    )
                )).all()
            )
        database_by_external_id = {row.external_runtime_id: row.id for row in rows if row.external_runtime_id}
        docker_ids = await self._docker.managed_runtime_ids()
        stopped_runtime_ids = getattr(self._docker, "stopped_runtime_ids", None)
        stopped = docker_ids & await stopped_runtime_ids() if stopped_runtime_ids is not None else set()
        actions = reconcile_actions(
            database_ids=set(database_by_external_id), docker_ids=docker_ids - stopped
        )
        if actions.mark_missing_failed:
            async with self._session_factory.begin() as session:
                for external_id in actions.mark_missing_failed:
                    runtime = await session.scalar(
                        select(SandboxRuntimeInstanceModel)
                        .where(SandboxRuntimeInstanceModel.id == database_by_external_id[external_id])
                        .with_for_update()
                    )
                    if runtime is not None and runtime.state != RuntimeState.DESTROYED:
                        runtime.state = RuntimeState.FAILED
                        runtime.failure_reason = "docker.container.stopped" if external_id in stopped else "docker.container.missing"
                        runtime.claim_nonce_hash = None
        for external_id in actions.destroy_orphans | stopped:
            try:
                self._faults.fail_if_configured("docker.destroy")
                await self._docker.destroy(external_id)
            except Exception:
                # It remains labelled and will be discovered again on the next pass.
                pass
        return ReconcileActions(actions.mark_missing_failed, actions.destroy_orphans | stopped)

    async def reconcile(self) -> ReconcileActions:
        """Fail DB rows for vanished containers and remove unmanaged-in-DB orphans."""
        self._faults.fail_if_configured("manager.reconcile")
        if self._require_host_lock and not settings.NLP_AGENT_SANDBOX_HOST_LOCK_FILE.strip():
            raise RuntimeError("Sandbox Manager host capacity lock is required for reconciliation")
        async with host_budget_lock(settings.NLP_AGENT_SANDBOX_HOST_LOCK_FILE):
            if isinstance(self._docker, DockerRuntimeAdapter):
                for name, deadline in await self._docker.scratch_reservations():
                    if deadline <= time.time():
                        try:
                            await self._docker.remove_classroom_runtime(name)
                        except Exception as error:
                            self._trace("sandbox.manager.scratch.cleanup_failed", error=type(error).__name__)
            actions = await self._reconcile_containers_locked()
        await self._retry_draining_runtimes()
        await self._destroy_unleased_assigned_runtimes()
        if (
            self._metrics_store is not None
            and time.monotonic() - self._last_metrics_sample_at
            >= max(5, int(settings.NLP_AGENT_SANDBOX_METRICS_SAMPLE_INTERVAL_S))
        ):
            self._last_metrics_sample_at = time.monotonic()
            try:
                from .metrics import record_sandbox_capacity_sample

                await record_sandbox_capacity_sample(self._session_factory, store=self._metrics_store)
            except Exception as error:
                self._trace("sandbox.manager.metrics.record_failed", error=type(error).__name__)
        await self.refill()
        await self._reap_files_mounts()
        return actions

    async def _reap_files_mounts(self) -> None:
        import os
        if os.getenv("SANDBOX_FILES_BRIDGE_WRITABLE", "false").lower() == "true":
            from server.storage.generated import purge_expired_staging_files
            await purge_expired_staging_files(self._session_factory)
        async with host_budget_lock(settings.NLP_AGENT_SANDBOX_HOST_LOCK_FILE):
            async with self._files_claim_lock:
                await self._reap_files_mounts_locked()

    async def _reap_files_mounts_locked(self) -> None:
        if not self._files_mounts.has_mounts:
            return
        # Count provisioned-but-not-yet-claimed containers as live users of
        # the mount as well; they are reserved with environment_id already set.
        async with self._session_factory() as session:
            active = (await session.execute(select(
                SandboxEnvironmentModel.owner_user_id, SandboxEnvironmentModel.workspace_id,
            ).join(SandboxRuntimeInstanceModel,
                SandboxRuntimeInstanceModel.environment_id == SandboxEnvironmentModel.id).where(
                SandboxRuntimeInstanceModel.state.in_(
                    ("creating", "created", RuntimeState.CLAIMING, RuntimeState.ASSIGNED, RuntimeState.DRAINING)
                ),
            ))).all()
        await self._files_mounts.reap(set(active))

    async def close(self) -> None:
        try:
            await self._files_mounts.reap(set())
        except Exception as error:
            self._trace("sandbox.manager.files_bridge.close_failed", error=str(error))

    async def _destroy_unleased_assigned_runtimes(self) -> None:
        """Lease expiry is authoritative even when an Outbox message was missed."""
        now = _utc_now()
        active_lease = exists(
            select(SandboxLeaseModel.id)
            .join(SessionModel, SessionModel.id == SandboxLeaseModel.auth_session_id)
            .join(UserModel, UserModel.id == SandboxLeaseModel.user_id)
            .where(
                SandboxLeaseModel.environment_id == SandboxRuntimeInstanceModel.environment_id,
                SandboxLeaseModel.state == "active",
                SandboxLeaseModel.expires_at > now,
                SessionModel.revoked_at.is_(None),
                SessionModel.expires_at > now,
                SessionModel.authorization_version == UserModel.authorization_version,
                UserModel.status == "active",
                UserModel.deleted_at.is_(None),
            )
        )
        async with self._session_factory() as session:
            runtime_ids = list(
                (await session.scalars(
                    select(SandboxRuntimeInstanceModel.id).where(
                        SandboxRuntimeInstanceModel.state == RuntimeState.ASSIGNED,
                        ~active_lease,
                    )
                )).all()
            )
        for runtime_id in runtime_ids:
            await self.destroy_runtime(runtime_id, reason="lease.not.active")

    async def execute_claimed(
        self,
        scope: SandboxScope,
        *,
        lease_id: str,
        runtime_id: str,
        generation: int,
        nonce: str | None,
        source: str,
        trace_id: str | None = None,
        span_id: str | None = None,
    ) -> dict[str, object]:
        """Fence a one-time browser command before it ever reaches Docker."""
        async with self._execution_semaphore:
            return await self._execute_claimed_admitted(
                scope, lease_id=lease_id, runtime_id=runtime_id, generation=generation,
                nonce=nonce, source=source, trace_id=trace_id, span_id=span_id,
            )

    async def _execute_claimed_admitted(
        self,
        scope: SandboxScope,
        *,
        lease_id: str,
        runtime_id: str,
        generation: int,
        nonce: str | None,
        source: str,
        trace_id: str | None = None,
        span_id: str | None = None,
    ) -> dict[str, object]:
        # Recheck authentication and consume the nonce AFTER queueing. A
        # logout, restart or role change while waiting must prevent execution.
        self._trace(
            "sandbox.manager.execute.started",
            runtime_id=runtime_id,
            lease_id=lease_id,
            trace_id=trace_id,
            span_id=span_id,
        )
        async with self._session_factory.begin() as session:
            lease = await session.get(SandboxLeaseModel, lease_id, with_for_update=True)
            runtime = await session.get(SandboxRuntimeInstanceModel, runtime_id, with_for_update=True)
            if (
                lease is None or runtime is None or lease.user_id != scope.owner_user_id
                or lease.auth_session_id != scope.auth_session_id
                or lease.workspace_id != scope.workspace_id
                or lease.state != "active"
                or lease.generation != runtime.generation or runtime.generation != generation
                or runtime.state != RuntimeState.ASSIGNED
                or runtime.environment_id != lease.environment_id
            ):
                raise PermissionError("sandbox command lease, generation, or nonce is invalid")
            auth_session = None if lease is None else await session.get(SessionModel, lease.auth_session_id)
            user = None if lease is None else await session.get(UserModel, lease.user_id)
            if lease is None or not auth_lifecycle_allows_execution(
                lease=lease,
                auth_session=auth_session,
                user=user,
                scope_generation=scope.generation,
                scope_workspace_id=scope.workspace_id,
                now=_utc_now(),
            ):
                raise PermissionError("sandbox authentication lifecycle is no longer active")
            if nonce is not None:
                if runtime.claim_nonce_hash is None or not warm_pool_service.validate_nonce(runtime.claim_nonce_hash, nonce):
                    raise PermissionError("sandbox command lease, generation, or nonce is invalid")
                runtime.claim_nonce_hash = None
            elif runtime.claim_nonce_hash is not None:
                raise PermissionError("sandbox command lease, generation, or nonce is invalid")
            runtime.last_heartbeat_at = _utc_now()
            external_id = runtime.external_runtime_id
        if not external_id:
            raise RuntimeError("claimed runtime has no container id")
        try:
            result = await self._docker.execute(external_id, source=source)
            self._trace(
                "sandbox.manager.execute.completed",
                runtime_id=runtime_id,
                status=result.get("status"),
                trace_id=trace_id,
                span_id=span_id,
            )
            return result
        except TimeoutError:
            # An interrupted kernel can retain a corrupt execution state; replace
            # it rather than letting a later command inherit an unknown process.
            await self.destroy_runtime(runtime_id, reason="execution.timeout")
            raise

    async def runtime_usage(
        self,
        scope: SandboxScope,
        *,
        lease_id: str,
        runtime_id: str,
        generation: int,
    ) -> dict[str, float | None]:
        """Return current public usage percentages for the caller's runtime."""
        async with self._session_factory() as session:
            runtime = await session.get(SandboxRuntimeInstanceModel, runtime_id)
            lease = await session.get(SandboxLeaseModel, lease_id)
            auth_session = None if lease is None else await session.get(SessionModel, lease.auth_session_id)
            user = None if lease is None else await session.get(UserModel, lease.user_id)
            if runtime is None:
                raise LookupError("sandbox runtime does not exist")
            if lease is None or not runtime_control_allows(
                scope=scope,
                lease=lease,
                runtime=runtime,
                expected_generation=generation,
                now=_utc_now(),
            ) or not auth_lifecycle_allows_execution(
                lease=lease,
                auth_session=auth_session,
                user=user,
                scope_generation=scope.generation,
                scope_workspace_id=scope.workspace_id,
                now=_utc_now(),
            ):
                raise PermissionError("sandbox usage is not authorized for this lease")
            external_id = runtime.external_runtime_id
        if not external_id:
            raise LookupError("sandbox runtime has no Docker container")
        usage_reader = getattr(self._docker, "usage", None)
        if not callable(usage_reader):
            return {"cpu_percent": None, "memory_percent": None}
        usage = await usage_reader(external_id)
        return {
            "cpu_percent": float(usage["cpu_percent"]),
            "memory_percent": float(usage["memory_percent"]),
        }

    async def _retry_draining_runtimes(self) -> None:
        async with self._session_factory() as session:
            runtime_ids = list(
                (await session.scalars(
                    select(SandboxRuntimeInstanceModel.id).where(
                        SandboxRuntimeInstanceModel.state == RuntimeState.DRAINING,
                        SandboxRuntimeInstanceModel.external_runtime_id.is_not(None),
                    )
                )).all()
            )
        for runtime_id in runtime_ids:
            async with self._session_factory() as session:
                runtime = await session.get(SandboxRuntimeInstanceModel, runtime_id)
                external_id = None if runtime is None else runtime.external_runtime_id
            if not external_id:
                continue
            try:
                self._faults.fail_if_configured("docker.destroy")
                await self._docker.destroy(external_id)
            except Exception as error:
                async with self._session_factory.begin() as session:
                    runtime = await session.get(SandboxRuntimeInstanceModel, runtime_id, with_for_update=True)
                    if runtime is not None:
                        runtime.failure_reason = f"destroy.retry: {error}"[:500]
                continue
            async with self._session_factory.begin() as session:
                await warm_pool_service.mark_destroyed(session, runtime_id)

    async def _fail_stale_provisioning(self, session: AsyncSession) -> None:
        deadline = _utc_now() - timedelta(minutes=5)
        rows = list(
            (await session.scalars(
                select(SandboxRuntimeInstanceModel)
                .where(
                    SandboxRuntimeInstanceModel.resource_profile_id == self._resource_profile_id,
                    or_(
                        SandboxRuntimeInstanceModel.state.in_(("creating", "created", RuntimeState.CLAIMING)),
                        and_(
                            SandboxRuntimeInstanceModel.state == RuntimeState.DRAINING,
                            SandboxRuntimeInstanceModel.external_runtime_id.is_(None),
                        ),
                    ),
                    SandboxRuntimeInstanceModel.updated_at < deadline,
                )
                .with_for_update()
            )).all()
        )
        for runtime in rows:
            runtime.state = RuntimeState.FAILED
            runtime.failure_reason = "pool.create.timeout"

    async def _create_one(self, *, runtime_id: str | None = None,files_mount: str | None = None, files_max_bytes: int | None = None) -> None:
        if runtime_id is None:
            runtime_id = str(uuid4())
            async with self._session_factory.begin() as session:
                session.add(
                    SandboxRuntimeInstanceModel(
                        id=runtime_id,
                        runtime_kind=self._runtime_kind,
                        image_digest=self._docker.image_digest,
                        resource_profile_id=self._resource_profile_id,
                        state="creating",
                    )
                )
        try:
            self._faults.fail_if_configured("docker.create")
            name = runtime_container_name(runtime_id)
            files_options = {"files_mount": files_mount} if files_mount else {}
            if files_max_bytes is not None:
                files_options["files_max_bytes"] = files_max_bytes
            if await self._docker.image_cached():
                external_id = await self._docker.create_l1(name=name, **files_options)
                async with self._session_factory.begin() as session:
                    runtime = await session.get(SandboxRuntimeInstanceModel, runtime_id, with_for_update=True)
                    if runtime is not None:
                        runtime.external_runtime_id = external_id
                        runtime.state = "created"
                await self._docker.start_l1(external_id)
            else:
                # L0 fallback: Docker resolves the pinned digest, then this
                # slot proceeds through the same L3 readiness gate.
                external_id = await self._docker.create_ready(name=name, claim_nonce="", **files_options)
            readiness = await wait_for_kernel_ready(self._docker, external_id)
            if not readiness:
                self._trace(
                    "sandbox.manager.kernel.not.ready",
                    runtime_id=runtime_id,
                    failure_reason=readiness.failure_reason,
                )
                self._faults.fail_if_configured("docker.destroy")
                await self._docker.destroy(external_id)
                raise RuntimeError(
                    readiness.failure_reason or "new sandbox kernel did not become ready"
                )
        except Exception as error:
            async with self._session_factory.begin() as session:
                runtime = await session.get(SandboxRuntimeInstanceModel, runtime_id, with_for_update=True)
                if runtime is not None:
                    runtime.state = RuntimeState.FAILED
                    runtime.failure_reason = str(error)[:500]
            return
        async with self._session_factory.begin() as session:
            runtime = await session.get(SandboxRuntimeInstanceModel, runtime_id, with_for_update=True)
            if runtime is not None and runtime.state in {"creating", "created"}:
                runtime.external_runtime_id = external_id
                runtime.state = "creating" if files_mount else ready_state_after_kernel_check(runtime.state)
                runtime.last_heartbeat_at = _utc_now()

    @dataclass(frozen=True)
    class _Counts:
        ready_count: int
        creating_count: int
        assigned_count: int
        total_count: int

    async def _counts(self, session: AsyncSession) -> _Counts:
        rows = list(
            (await session.scalars(
                select(SandboxRuntimeInstanceModel.state).where(
                    SandboxRuntimeInstanceModel.resource_profile_id == self._resource_profile_id,
                    SandboxRuntimeInstanceModel.state.in_(
                        (
                            RuntimeState.READY_UNBOUND,
                            "creating",
                            "created",
                            RuntimeState.CLAIMING,
                            RuntimeState.ASSIGNED,
                            RuntimeState.DRAINING,
                        )
                    ),
                )
            )).all()
        )
        scratch_count = (len(await self._docker.scratch_reservations())
                         if isinstance(self._docker, DockerRuntimeAdapter) else 0)
        return self._Counts(
            ready_count=sum(state == RuntimeState.READY_UNBOUND for state in rows),
            creating_count=sum(state in {"creating", "created"} for state in rows),
            assigned_count=sum(state == RuntimeState.ASSIGNED for state in rows),
            total_count=len(rows) + scratch_count + (await self._docker.classroom_runtime_count()
                                    if settings.NLP_AGENT_SANDBOX_CLASSROOM_TASKS_ENABLED else 0),
        )
