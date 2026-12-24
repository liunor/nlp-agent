"""Reconcile classroom tasks with a fixed, independently supervised Runner."""

from __future__ import annotations

import asyncio
import codecs
from collections import deque
from datetime import UTC, timedelta
import logging
from time import perf_counter
from typing import Awaitable, Callable
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import defer

from server.infrastructure.mysql.models import SandboxClassroomQueueModel, SandboxClassroomTaskModel as Task

from .classroom_tasks import _utc_now
from .runner_contracts import (
    PROFILES, ResidentRunner, RunnerAttempt, RunnerEvent, RunnerFile, RunnerResult, RunnerSnapshot, decode_inputs,
)
from .classroom_worker_services import (
    authorize_classroom_continuation,
    authorize_classroom_task,
    publish_classroom_result,
)


ACTIVE_STATES = ("preparing", "running", "collecting", "recovering", "cancelling")
OUTPUT_LIMIT = 64_000
EVENT_PAGE_SIZE = 128
logger = logging.getLogger(__name__)


class ClassroomWorker:
    """A poller bound to one Runner generation, with no lock held during RPC."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        runner: ResidentRunner,
        *,
        runner_id: str,
        runner_epoch: str,
        workspace_id: str | None = None,
        authorize: Callable[[AsyncSession, Task], Awaitable[bool]] | None = None,
        publish: Callable[[AsyncSession, Task, RunnerResult], Awaitable[None]] = publish_classroom_result,
        slots: int = 2,
        profile_version: str = "python-base",
        budget: tuple[int, int, int] = (1000, 1024, 64),
        drain: bool = False,
        attempt_seconds: int = 60,
    ) -> None:
        if slots < 1 or attempt_seconds < 1:
            raise ValueError("Classroom Worker requires positive slots and attempt deadline.")
        self.session_factory = session_factory
        self.runner = runner
        self.runner_id = runner_id
        self.runner_epoch = runner_epoch
        self.workspace_id = workspace_id
        self.authorize = authorize or authorize_classroom_task
        self.authorize_continuation = authorize or authorize_classroom_continuation
        self.publish = publish
        if profile_version not in PROFILES or len(budget) != 3 or any(
            cost > limit for cost, limit in zip(PROFILES[profile_version], budget, strict=True)
        ):
            raise ValueError("Invalid classroom profile or insufficient Runner budget.")
        self.profile_version = profile_version
        self.budget = budget
        self.drain = drain
        self.slots = slots
        self.attempt_seconds = attempt_seconds
        self.quarantined = False
        self._ready = False
        self._poll_lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._capacity = asyncio.Semaphore(slots)
        self._ack_capacity = asyncio.Semaphore(slots)
        self._released: deque[tuple[float, str]] = deque(maxlen=slots)
        self._failed: set[RunnerAttempt] = set()
        self._inflight: dict[RunnerAttempt, asyncio.Task] = {}
        self._recheck: set[str] = set()
        self._follow_up: asyncio.TimerHandle | None = None
        self.on_change: Callable[[str, str, str], None] | None = None

    @property
    def accepting_tasks(self) -> bool:
        return self._ready and not (self.drain or self.quarantined or self._failed)

    def wake(self, task_id: str | None = None) -> None:
        if task_id and any(a.task_id == task_id for a in self._inflight):
            self._recheck.add(task_id)
        self._wake.set()

    def _changed(self, owner: str, workspace: str, task_id: str) -> None:
        if self.on_change is not None:
            try:
                self.on_change(owner, workspace, task_id)
            except Exception:
                logger.exception("classroom task notification failed")

    def _check_soon(self) -> None:
        # Coalesce starts from the same batch into one early output check.
        if self._follow_up is None:
            def trigger() -> None:
                self._follow_up = None
                self.wake()
            self._follow_up = asyncio.get_running_loop().call_later(0.08, trigger)

    async def run(self) -> None:
        try:
            while True:
                self._wake.clear()
                try:
                    await self.poll(wait=False)
                except Exception:
                    logger.exception("classroom Runner reconciliation failed")
                try:
                    async with asyncio.timeout(0.4):
                        await self._wake.wait()
                except TimeoutError:
                    pass
        finally:
            self._ready = False
            for job in self._inflight.values():
                job.cancel()
            await asyncio.gather(*self._inflight.values(), return_exceptions=True)
            self._inflight.clear()
            self._recheck.clear()
            if self._follow_up is not None:
                self._follow_up.cancel()
                self._follow_up = None

    async def _step(self, attempt: RunnerAttempt) -> Exception | None:
        try:
            async with asyncio.timeout(10):
                await self._reconcile(attempt)
            self._failed.discard(attempt)
        except Exception as error:
            self._failed.add(attempt)
            logger.exception("classroom attempt reconciliation failed")
            return error
        finally:
            self._inflight.pop(attempt, None)
            if attempt.task_id in self._recheck:
                self._recheck.discard(attempt.task_id)
                self.wake()
        return None

    async def poll(self, *, wait: bool = True) -> None:
        """Background passes skip busy attempts. Explicit passes wait for results."""
        async with self._poll_lock:
            try:
                async with asyncio.timeout(10):
                    ready = await self.runner.ready()
                pending = await self._claim_and_list(ready)
            except Exception:
                self._ready = False
                raise
            self._ready = ready
            self._failed.intersection_update(pending)
            for attempt in pending:
                if attempt not in self._inflight:
                    self._inflight[attempt] = asyncio.create_task(self._step(attempt))
            if wait:
                results = await asyncio.gather(*self._inflight.values())
                errors = [result for result in results if result is not None]
                if errors:
                    raise ExceptionGroup("Classroom task reconciliation failed.", errors)

    async def _claim_and_list(self, ready: bool) -> list[RunnerAttempt]:
        async with self.session_factory.begin() as db:
            queue = await db.get(SandboxClassroomQueueModel, 1, with_for_update=True)
            if queue is None:
                raise RuntimeError("Classroom task storage is unavailable.")
            # A replacement generation cannot attest to cleanup of its predecessor.
            stale = await db.scalar(select(Task.id).where(
                Task.runner_id == self.runner_id, Task.runner_epoch != self.runner_epoch,
                Task.status.in_(ACTIVE_STATES) | Task.result_ack_pending.is_(True),
            ).limit(1))
            self.quarantined = stale is not None
            # Scheduling needs only identity, state and cost, even for large uploads.
            schedule = select(Task).options(defer(Task.source), defer(Task.input_snapshot), defer(Task.output))
            assigned = (
                await db.scalars(
                    schedule.where(
                        Task.runner_id == self.runner_id,
                        Task.runner_epoch == self.runner_epoch,
                        Task.status.in_(ACTIVE_STATES) | Task.result_ack_pending.is_(True),
                    )
                )
            ).all()
            attempts = [self._attempt(task) for task in assigned]
            available = self.slots - sum(task.status in ACTIVE_STATES for task in assigned)
            now = _utc_now()
            await db.execute(
                update(Task).where(Task.status == "queued", Task.wait_until <= now)
                .values(status="expired", active_owner_id=None, source=None, input_snapshot=None)
            )
            if not ready or self.quarantined or available <= 0:
                return attempts

            filters = [Task.status == "queued", Task.wait_until > now, Task.execution_backend == "resident_runner"]
            if self.workspace_id is not None:
                filters.append(Task.workspace_id == self.workspace_id)
            waiting = (
                await db.scalars(
                    schedule.where(*filters)
                    .order_by(Task.created_at, Task.id)
                    .limit(available)
                    .with_for_update(skip_locked=True)
                )
            ).all()
            remaining = list(self.budget)
            for active in assigned:
                if active.status in ACTIVE_STATES:
                    for i, cost in enumerate(PROFILES[active.profile_version]):
                        remaining[i] -= cost
            for task in waiting:
                costs = PROFILES[task.profile_version]
                # Preserve FIFO so small jobs cannot starve the oldest heavy job.
                if any(cost > remaining[i] for i, cost in enumerate(costs)):
                    break
                for i, cost in enumerate(costs):
                    remaining[i] -= cost
                task.claim_epoch += 1
                task.attempt_id = str(uuid4())
                task.runner_id = self.runner_id
                task.runner_epoch = self.runner_epoch
                task.attempt_deadline = now + timedelta(seconds=self.attempt_seconds)
                task.status = "preparing"
                attempts.append(self._attempt(task))
            claimed = [
                (task.owner_user_id, task.workspace_id, task.id, task.attempt_id, task.created_at)
                for task in waiting if task.status == "preparing"
            ]
        for owner, workspace, task_id, attempt_id, created in claimed:
            logger.info("classroom claim task=%s attempt=%s runner=%s queue_wait_ms=%.2f",
                        task_id, attempt_id, self.runner_id, (now - created).total_seconds() * 1000)
            if self._released:
                released, previous = self._released.popleft()
                logger.info("classroom refill runner=%s previous=%s task=%s slot_refill_ms=%.2f",
                            self.runner_id, previous, task_id, (perf_counter() - released) * 1000)
            self._changed(owner, workspace, task_id)
        if len(claimed) < available:
            # Do not include idle time without queued work in the next sample.
            self._released.clear()
        return attempts

    def _attempt(self, task: Task) -> RunnerAttempt:
        if task.attempt_id is None:
            raise RuntimeError("Classroom task is missing its Runner attempt.")
        return RunnerAttempt(task.id, task.attempt_id, task.claim_epoch, self.runner_id, self.runner_epoch)

    async def _task(
        self, db: AsyncSession, attempt: RunnerAttempt, *, lock: bool = False, include_inputs: bool = False
    ) -> Task | None:
        query = select(Task).where(
            Task.id == attempt.task_id,
            Task.claim_epoch == attempt.claim_epoch,
            Task.attempt_id == attempt.attempt_id,
            Task.runner_id == attempt.runner_id,
            Task.runner_epoch == attempt.runner_epoch,
        )
        if not include_inputs:
            query = query.options(defer(Task.source), defer(Task.input_snapshot))
        return await db.scalar(query.with_for_update() if lock else query)

    async def _reconcile(self, attempt: RunnerAttempt) -> None:
        async with self._capacity:
            needs_ack = await self._sync_attempt(attempt)
        # Cleanup and the result transaction are complete. Keep the attempt
        # in flight for retry safety, but let the next job use this slot.
        if needs_ack:
            async with self._ack_capacity:
                await self._acknowledge(attempt)

    async def _sync_attempt(self, attempt: RunnerAttempt) -> bool:
        """Return whether a durable result needs acknowledgement."""
        async with self.session_factory() as db:
            task = await self._task(db, attempt)
            if task is None:
                return False
            ack_pending = task.result_ack_pending
            owner, workspace = task.owner_user_id, task.workspace_id
            profile = task.profile_version
            state = task.status
            deadline = task.attempt_deadline
            start_requested = task.start_requested
            cursor = (task.output or {}).get("sequence", 0)
            # A lost start response may leave a running attempt in preparing.
            # _prepare_start still requires a live session before every start RPC.
            check = self.authorize_continuation if start_requested else self.authorize
            authorized = state not in ACTIVE_STATES or await check(db, task)
        if ack_pending:
            return True
        if state not in ACTIVE_STATES or deadline is None:
            return False

        sync_started = perf_counter()
        # Cancellation must not depend on a successful output or artifact read.
        cancelling = not authorized or state == "cancelling"
        aggregate = getattr(self.runner, "supports_sync", False) is True

        async def read_remote() -> RunnerSnapshot:
            if aggregate:
                return await self.runner.sync(attempt, after=cursor, limit=EVENT_PAGE_SIZE)
            return RunnerSnapshot(await self.runner.status(attempt))

        snapshot = RunnerSnapshot(None) if cancelling else await read_remote()
        remote = snapshot.status
        deadline_reached = deadline <= _utc_now() and (remote is None or not remote.cleanup_confirmed)
        if deadline_reached and not cancelling:
            # Persist the reason before the RPC so a lost cancel response is recoverable.
            async with self.session_factory.begin() as db:
                task = await self._task(db, attempt, lock=True)
                if task is None or task.status not in ACTIVE_STATES:
                    return False
                if task.status != "cancelling":
                    task.exit_reason = "timed_out"
                    task.status = "cancelling"
        if cancelling or deadline_reached:
            await self.runner.cancel(attempt)
            snapshot = await read_remote()
            remote = snapshot.status
        elif remote is None and start_requested:
            # An earlier start may have run. Keep its budget and identity until
            # the original Runner confirms cleanup or the deadline is reached.
            async with self.session_factory.begin() as db:
                task = await self._task(db, attempt, lock=True)
                changed = task is not None and task.status in ACTIVE_STATES and task.status not in {"cancelling", "recovering"}
                if changed:
                    task.status = "recovering"
            if changed:
                self._changed(owner, workspace, attempt.task_id)
            return False
        elif remote is None or remote.state == "reserved":
            reserving = perf_counter()
            reservation = await self.runner.reserve(
                attempt, profile_version=profile, expires_at=deadline.replace(tzinfo=UTC)
            )
            reserved = perf_counter()
            prepared = await self._prepare_start(attempt)
            if prepared is None:
                await self.runner.cancel(attempt)
                self._check_soon()
                return False
            source, inputs = prepared
            starting = perf_counter()
            await self.runner.start(reservation, source=source, inputs=inputs)
            logger.info("classroom start task=%s attempt=%s lookup_ms=%.2f reserve_ms=%.2f prepare_ms=%.2f start_ms=%.2f",
                        attempt.task_id, attempt.attempt_id, (reserving - sync_started) * 1000,
                        (reserved - reserving) * 1000, (starting - reserved) * 1000, (perf_counter() - starting) * 1000)
            self._check_soon()
            return False

        if remote is None:
            return False
        if not aggregate:
            events = await self.runner.events(attempt, after=cursor, limit=EVENT_PAGE_SIZE)
            result = await self.runner.result(attempt) if remote.cleanup_confirmed else None
        else:
            events, result = snapshot.events, snapshot.result

        # Idle polls still check authorization, but need no row lock or write.
        if (authorized and not deadline_reached and state in {"running", "collecting"}
                and remote.state == state and not remote.cleanup_confirmed and not events and result is None):
            return False

        writing = perf_counter()
        async with self.session_factory.begin() as db:
            task = await self._task(db, attempt, lock=True)
            if task is None or task.status not in ACTIVE_STATES:
                return False
            task.output = self._append_events(task.output or {}, events, retain_text=authorized)
            if not authorized:
                task.status = "cancelling"
                task.output = {
                    "sequence": task.output["sequence"],
                    "started_at": task.output.get("started_at"),
                }
            if remote.state in {"running", "collecting"} and task.status != "cancelling":
                task.status = remote.state
            finalized = result is not None and task.output["sequence"] == result.last_event_sequence
            if finalized:
                assert result is not None
                authorized = authorized and await self.authorize_continuation(db, task)
                if authorized and task.status != "cancelling":
                    for stream in ("stdout", "stderr"):
                        tail = bytes.fromhex(task.output.pop(f"{stream}_tail", ""))
                        task.output[stream] += tail.decode("utf-8", errors="replace")
                timed_out = task.exit_reason == "timed_out" or result.reason == "timed_out"
                task.exit_reason = "timed_out" if timed_out else result.reason
                if authorized:
                    task.output["peak_memory_bytes"] = result.peak_memory_bytes
                if authorized and timed_out:
                    task.status = "timed_out"
                elif not authorized or task.status == "cancelling" or result.reason == "cancelled":
                    task.status = "cancelled"
                else:
                    task.status = "completed" if result.reason == "exited" and result.exit_code == 0 else "failed"
                await self.publish(db, task, result)
                if not authorized:
                    task.output = None
                task.source = None
                task.input_snapshot = None
                task.active_owner_id = None
                task.result_ack_pending = True
            changed = task.status != state or (task.output or {}).get("sequence", 0) != cursor
        logger.info("classroom sync task=%s attempt=%s sync_ms=%.2f write_commit_ms=%.2f finalized=%s",
                    attempt.task_id, attempt.attempt_id, (writing - sync_started) * 1000,
                    (perf_counter() - writing) * 1000, finalized)
        if changed:
            self._changed(owner, workspace, attempt.task_id)
        if finalized:
            self._released.append((perf_counter(), attempt.task_id))
            self.wake()
            return True
        if changed and (state == "preparing" or len(events) == EVENT_PAGE_SIZE):
            self._check_soon()
        return False

    async def _prepare_start(self, attempt: RunnerAttempt) -> tuple[str, tuple[RunnerFile, ...]] | None:
        async with self.session_factory.begin() as db:
            task = await self._task(db, attempt, lock=True, include_inputs=True)
            if task is None or task.status != "preparing" or task.source is None:
                return None
            if task.wait_until <= _utc_now() or not await self.authorize(db, task):
                task.status = "cancelling"
                return None
            task.start_requested = True
            return task.source, decode_inputs(task.input_snapshot or [])

    async def _acknowledge(self, attempt: RunnerAttempt) -> None:
        started = perf_counter()
        await self.runner.acknowledge_result(attempt)
        logger.info("classroom ack task=%s attempt=%s ack_ms=%.2f", attempt.task_id, attempt.attempt_id,
                    (perf_counter() - started) * 1000)
        async with self.session_factory.begin() as db:
            task = await self._task(db, attempt, lock=True)
            if task is not None:
                task.result_ack_pending = False

    @staticmethod
    def _append_events(output: dict, events: tuple[RunnerEvent, ...], *, retain_text: bool) -> dict:
        output = {"sequence": 0, "bytes": 0, "stdout": "", "stderr": "", "truncated": False, **output}
        for event in events:
            if event.sequence <= output["sequence"]:
                continue
            if event.sequence != output["sequence"] + 1:
                break
            output["sequence"] = event.sequence
            if event.kind == "started":
                output["started_at"] = _utc_now().isoformat()
            elif event.kind == "output_truncated":
                output["truncated"] = True
            elif retain_text and event.kind in {"stdout", "stderr"}:
                remaining = OUTPUT_LIMIT - output["bytes"]
                data = event.content[:remaining]
                output["bytes"] += len(data)
                output["truncated"] |= len(data) < len(event.content)
                decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
                decoder.setstate((bytes.fromhex(output.get(f"{event.kind}_tail", "")), 0))
                output[event.kind] += decoder.decode(data, final=False)
                output[f"{event.kind}_tail"] = decoder.getstate()[0].hex()
        return output
