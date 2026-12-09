"""Run durable classroom submissions in the isolated Manager process."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from uuid import uuid4
from pathlib import Path, PureWindowsPath

from sqlalchemy import func, select

from configs.settings import settings
from server.infrastructure.mysql.models import SandboxExecutionModel, SandboxTaskModel as Task, SessionModel, UserModel
from server.rbac.service import rbac_service
from .tasks import expire_waiting_tasks, lock_queue
from .artifact_persistence import persist_runtime_artifacts, normalized_runtime_artifacts
from .contracts import SandboxScope
from .service import sandbox_lifecycle_service

log = logging.getLogger(__name__)


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


async def _authorized(db, task, *, require_session):
    user = await db.get(UserModel, task.owner_user_id)
    if not user or user.status != "active" or user.deleted_at or user.authorization_version != task.authorization_version:
        return False
    if require_session:
        session = await db.get(SessionModel, task.auth_session_id)
        if (not session or session.revoked_at or session.expires_at <= _now()
                or session.user_id != task.owner_user_id or session.workspace_id != task.workspace_id
                or session.authorization_version != task.authorization_version):
            return False
    principal = await rbac_service.principal_for_user_id(db, task.owner_user_id)
    try:
        principal.require_workspace(task.workspace_id)
    except PermissionError:
        return False
    return True


class ClassroomWorker:
    def __init__(self, sessions, manager, runtime, events, namespace):
        self.sessions = sessions
        self.manager = manager
        self.runtime = runtime
        self.events = events
        self.namespace = namespace

    def name(self, claim_id):
        return f"nova-class-{self.namespace}-{claim_id}"

    async def recover_one(self):
        async with self.sessions.begin() as db:
            task = await db.scalar(select(Task).where(
                Task.cleanup_pending.is_(True), Task.claim_until <= _now(),
            ).order_by(Task.claim_until).limit(1).with_for_update(skip_locked=True))
            if not task:
                return
            task_id, claim_id = task.id, task.claim_id
            task.claim_until = _now() + timedelta(seconds=90)
            if task.status == "preparing":
                task.status = "recovering"
            if task.status in {"running", "collecting"}:
                task.status = "failed"
                task.source = task.input_files = None
        await self.cleanup(task_id, claim_id)

    async def cleanup(self, task_id, claim_id):
        await self.runtime.remove_classroom_runtime(self.name(claim_id))
        async with self.sessions.begin() as db:
            task = await db.get(Task, task_id, with_for_update=True)
            if task and task.claim_id == claim_id:
                task.cleanup_pending = False
                if task.status == "recovering" and task.wait_until > _now():
                    task.status = "queued"
                    task.heavy_slot = task.claim_id = task.claim_until = None
                    return
                if task.status == "recovering":
                    task.status = "expired"
                    task.source = task.input_files = None
                if task.status == "cancelling":
                    task.status = "cancelled"
                    task.source = task.input_files = None
                task.heavy_slot = task.claim_until = task.active_owner_id = task.queue_slot = None

    async def run_one(self):
        async with self.sessions.begin() as db:
            await lock_queue(db)
            await expire_waiting_tasks(db, _now())
            # Prefer the least recently served workspace; preserve arrival order within it.
            history = select(Task.workspace_id, func.max(Task.dispatched_at).label("last_run")).group_by(
                Task.workspace_id).subquery()
            choices = select(Task).outerjoin(history, history.c.workspace_id == Task.workspace_id).where(Task.status == "queued")
            if await db.scalar(select(Task.id).where(Task.heavy_slot == 1).limit(1)):
                choices = choices.where(Task.resource_profile == "base")
            task = await db.scalar(choices.order_by(history.c.last_run, Task.created_at, Task.id)
                                   .limit(1).with_for_update(skip_locked=True))
            if not task:
                return False
            if not await _authorized(db, task, require_session=True):
                task.status = "cancelled"
                task.source = task.input_files = task.active_owner_id = task.queue_slot = None
                return True
            task_id, owner, source, inputs = task.id, task.owner_user_id, task.source, task.input_files
            timeout = 30 if task.resource_profile == "heavy" else 15
            scope = SandboxScope(owner, task.auth_session_id, task.workspace_id, task.authorization_version, task.wait_until)
            claim_id = str(uuid4())
            task.heavy_slot = 1 if task.resource_profile == "heavy" else None
            task.dispatched_at = _now()
            task.status, task.claim_id, task.cleanup_pending = "preparing", claim_id, True
            task.claim_until = _now() + timedelta(seconds=90)
        outcome, truncated = "failed", False
        peak = None
        payload = []
        try:
            runtime_id = await self.manager.prepare_classroom_runtime(self.name(claim_id))
            if runtime_id is None:
                async with self.sessions.begin() as db:
                    task = await db.get(Task, task_id, with_for_update=True)
                    if task.claim_id == claim_id and task.status == "preparing":
                        task.status, task.cleanup_pending = "queued", False
                        task.heavy_slot = task.claim_id = task.claim_until = None
                        return False
                return True
            await self.runtime.classroom_files(runtime_id, inputs or [])
            async with self.sessions.begin() as db:
                task = await db.get(Task, task_id, with_for_update=True)
                if task.claim_id != claim_id or task.status != "preparing" or not await _authorized(db, task, require_session=True):
                    outcome = "cancelled"
                    return True
                if task.wait_until <= _now():
                    outcome = "expired"
                    return True
            async def started():
                async with self.sessions.begin() as db:
                    current = await db.get(Task, task_id, with_for_update=True)
                    if (current.claim_id != claim_id or current.status != "preparing" or current.wait_until <= _now()
                            or not await _authorized(db, current, require_session=True)):
                        raise PermissionError("Classroom task is no longer authorized to start")
                    current.status = "running"
                    current.queue_slot = None
                await self.events.append(task_id, user_id=owner, event_type="execution.started", payload={})

            async def output(channel, message):
                await self.events.append(task_id, user_id=owner, event_type="execution.output",
                                         payload={"stream": channel, "text": message})

            execution = asyncio.create_task(self.runtime.execute_classroom_script(
                runtime_id, source, output, on_start=started, timeout_seconds=timeout, output_limit_bytes=64_000))
            try:
                while not execution.done():
                    await asyncio.wait({execution}, timeout=0.5)
                    async with self.sessions() as db:
                        task = await db.get(Task, task_id)
                        if task.claim_id != claim_id or task.status not in {"preparing", "running"} or not await _authorized(db, task, require_session=False):
                            outcome = "cancelled"
                            return True
                exit_code, truncated = execution.result()
                outcome = "completed" if exit_code == 0 else "failed"
                peak = await self.runtime.classroom_peak_memory(runtime_id)
                if outcome == "completed":
                    async with self.sessions.begin() as db:
                        task = await db.get(Task, task_id, with_for_update=True)
                        if task.status != "running" or task.claim_id != claim_id:
                            outcome = "cancelled"
                            return True
                        task.status = "collecting"
                    outcome = "failed"
                    payload = await self.runtime.classroom_files(runtime_id)
                    if not isinstance(payload, list) or len(normalized_runtime_artifacts(payload)) != len(payload):
                        raise ValueError("Invalid classroom artifacts")
                    for item in payload:
                        path = PureWindowsPath(item["name"])
                        if path.drive or "\\" in item["name"] or ":" in item["name"] or path.is_reserved():
                            raise ValueError("Invalid classroom artifact name")
                    outcome = "completed"
            finally:
                execution.cancel()
                await asyncio.gather(execution, return_exceptions=True)
        except TimeoutError:
            outcome = "timed_out"
        finally:
            owns_claim = False
            try:
                async with self.sessions.begin() as db:
                    task = await db.get(Task, task_id, with_for_update=True)
                    owns_claim = (task.claim_id == claim_id and task.cleanup_pending
                                  and task.status in {"preparing", "running", "collecting", "cancelling"})
                    if owns_claim:
                        if outcome == "completed" and not await _authorized(db, task, require_session=False):
                            outcome = "cancelled"
                        if payload and outcome == "completed" and task.status != "cancelling":
                            root = settings.NLP_AGENT_SANDBOX_ARTIFACT_STORE_ROOT.strip()
                            if not root:
                                raise RuntimeError("Classroom artifact storage is unavailable")
                            env = await sandbox_lifecycle_service.ensure_environment(db, scope)
                            db.add(SandboxExecutionModel(id=task_id, owner_user_id=owner, workspace_id=scope.workspace_id,
                                environment_id=env.id, actor_type="student", request_id=task_id,
                                status="completed", generation=env.generation, completed_at=_now()))
                            await db.flush()
                            persist_runtime_artifacts(db=db, execution_id=task_id, owner_user_id=owner, payload=payload,
                                store_root=Path(root), ttl_seconds=settings.NLP_AGENT_SANDBOX_ARTIFACT_TTL_S)
                        task.status = "cancelling" if outcome == "cancelled" or task.status == "cancelling" else outcome
                        task.output_truncated = truncated
                        task.peak_memory_bytes = peak
                        task.source = task.input_files = None
            except BaseException:
                # Stop the container even when the result transaction cannot commit.
                # A surviving reservation stays visible until recovery confirms cleanup.
                await self.runtime.remove_classroom_runtime(self.name(claim_id))
                async with self.sessions.begin() as db:
                    task = await db.get(Task, task_id, with_for_update=True)
                    if task.claim_id == claim_id and task.cleanup_pending:
                        if task.status != "cancelling":
                            task.status = "failed"
                        task.source = task.input_files = None
                        task.claim_until = _now()
                raise
            if owns_claim:
                await self.cleanup(task_id, claim_id)
        return True

    async def serve(self):
        while True:
            try:
                await self.recover_one()
                async with self.manager.classroom_execution_slot():
                    worked = await self.run_one()
                if worked:
                    continue
            except Exception:
                log.exception("Classroom task worker iteration failed")
            await asyncio.sleep(0.35)
