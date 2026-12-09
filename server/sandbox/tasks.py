"""Classroom queue operations. The caller owns the short database transaction."""

import json

from configs.settings import settings
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from server.infrastructure.mysql.models import SandboxTaskModel as Task, SandboxTaskQueueModel
from .contracts import SandboxScope


class TaskConflict(ValueError):
    pass


class TaskQueueFull(RuntimeError):
    pass


def _owned(scope: SandboxScope):
    return select(Task).where(Task.owner_user_id == scope.owner_user_id, Task.workspace_id == scope.workspace_id)


async def expire_waiting_tasks(db: AsyncSession, now: datetime) -> None:
    expired = await db.scalars(select(Task).where(
        Task.status == "queued", Task.wait_until <= now,
    ).limit(256).with_for_update(skip_locked=True))
    for task in expired:
        task.status = "expired"
        task.active_owner_id = task.queue_slot = task.source = task.input_files = None
    await db.flush()


async def lock_queue(db):
    gate = await db.scalar(select(SandboxTaskQueueModel.id).where(SandboxTaskQueueModel.id == 1).with_for_update())
    if gate is None:
        raise RuntimeError("Classroom queue migration is incomplete")


async def submit_task(db: AsyncSession, scope: SandboxScope, *, request_key: str, source: str,
                      queue_limit: int, wait_seconds: int, input_versions: tuple = (), load_inputs=None) -> Task:
    if not 1 <= len(source) <= 20_000 or not request_key.isascii() or not 1 <= len(request_key) <= 128:
        raise ValueError("Invalid classroom submission.")
    if queue_limit < 1 or wait_seconds < 1:
        raise ValueError("Invalid classroom queue configuration.")
    digest = sha256(json.dumps([source, input_versions], ensure_ascii=False).encode("utf-8")).hexdigest()
    owner = scope.owner_user_id
    # Copy selected bytes before taking the shared queue lock. A network retry
    # can resolve a durable request even after the selected file has changed.
    lookup = _owned(scope).where(Task.request_key == request_key)
    prior = await db.scalar(lookup)
    inputs = await load_inputs() if prior is None and load_inputs else []
    await lock_queue(db)
    now = datetime.now(UTC).replace(tzinfo=None)
    await expire_waiting_tasks(db, now)
    existing = await db.scalar(lookup.with_for_update().execution_options(populate_existing=True))
    if existing:
        if existing.source_hash != digest:
            raise TaskConflict("This request key already identifies a different script.")
        return existing
    if await db.scalar(select(Task.id).where(Task.active_owner_id == owner).with_for_update()):
        raise TaskConflict("A classroom task is already active.")
    occupied = set((await db.scalars(select(Task.queue_slot).where(Task.queue_slot.is_not(None)).with_for_update())).all())
    heavy_scripts = settings.NLP_AGENT_SANDBOX_CLASSROOM_HEAVY_SCRIPT_HASHES.lower().split(",")
    profile = "heavy" if sha256(source.encode()).hexdigest() in {h.strip() for h in heavy_scripts} else "base"
    slot = next((candidate for candidate in range(queue_limit) if candidate not in occupied), None)
    if slot is None:
        raise TaskQueueFull("Classroom submission queue is full.")
    task = Task(
        id=str(uuid4()), owner_user_id=owner, active_owner_id=owner, workspace_id=scope.workspace_id,
        auth_session_id=scope.auth_session_id, resource_profile=profile, authorization_version=scope.generation,
        request_key=request_key, source=source, source_hash=digest, input_files=inputs, status="queued",
        queue_slot=slot, created_at=now, wait_until=now + timedelta(seconds=wait_seconds),
    )
    db.add(task)
    await db.flush()
    return task


async def get_task(db: AsyncSession, scope: SandboxScope, task_id: str) -> Task | None:
    return await db.scalar(_owned(scope).where(Task.id == task_id))


async def cancel_task(db: AsyncSession, scope: SandboxScope, task_id: str) -> Task | None:
    task = await db.scalar(_owned(scope).where(Task.id == task_id).with_for_update())
    if task and task.status == "queued":
        task.status = "cancelled"
        task.queue_slot = task.active_owner_id = task.source = task.input_files = None
        await db.flush()
    elif task and task.status in {"preparing", "running", "collecting", "recovering"}:
        task.status = "cancelling"
        await db.flush()
    return task
