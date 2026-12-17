"""Short database transactions for classroom submissions."""

import json
from time import perf_counter
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import uuid4

from sqlalchemy import and_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from server.infrastructure.mysql.models import SandboxClassroomQueueModel, SandboxClassroomTaskModel

from .contracts import SandboxScope
from .runner_contracts import decode_inputs


class ClassroomInputError(ValueError):
    pass


class ClassroomTaskConflict(ValueError):
    pass


class ClassroomQueueFull(RuntimeError):
    pass


class ClassroomUnavailable(RuntimeError):
    pass


def _utc_now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _owned_tasks(scope: SandboxScope):
    return select(SandboxClassroomTaskModel).where(
        SandboxClassroomTaskModel.owner_user_id == scope.owner_user_id,
        SandboxClassroomTaskModel.workspace_id == scope.workspace_id,
    )


async def submit_classroom_task(
    db: AsyncSession,
    scope: SandboxScope,
    *,
    source: str,
    inputs: list[dict] | None = None,
    profile_version: str = "python-base",
    request_key: str,
    accepting_tasks: bool,
    queue_limit: int = 64,
    wait_seconds: int = 60,
) -> SandboxClassroomTaskModel:
    task_model = SandboxClassroomTaskModel
    source_hash = sha256(source.encode("utf-8")).hexdigest()
    input_hash = None
    if inputs:
        try:
            decode_inputs(inputs)
        except ValueError as error:
            raise ClassroomInputError("Invalid input filename, size or SHA-256 digest.") from error
        manifest = [(item["path"], item["sha256"]) for item in inputs]
        input_hash = sha256(json.dumps(manifest).encode()).hexdigest()
    # The queue row must still be locked when the request key is new.
    queue_model = SandboxClassroomQueueModel
    lookup = (
        select(queue_model.id, task_model)
        .select_from(queue_model)
        .outerjoin(task_model, and_(
            task_model.owner_user_id == scope.owner_user_id,
            task_model.workspace_id == scope.workspace_id,
            task_model.request_key == request_key,
        ))
        .where(queue_model.id == 1)
        .options(defer(task_model.source), defer(task_model.input_snapshot))
        .with_for_update()
    )
    checkout = perf_counter()
    await db.connection()
    lookup_started = perf_counter()
    queue_row = (await db.execute(lookup)).one_or_none()
    db.info["classroom_submit"] = (checkout, lookup_started, perf_counter())
    if queue_row is None:
        raise ClassroomUnavailable("Classroom task storage is unavailable.")
    _, existing = queue_row
    if existing is not None:
        if existing.source_hash != source_hash or existing.input_hash != input_hash:
            raise ClassroomTaskConflict("This request key already identifies another script.")
        return existing
    if not accepting_tasks:
        raise ClassroomUnavailable("The classroom Runner is unavailable.")

    now = _utc_now()
    await db.execute(
        update(task_model)
        .where(task_model.status == "queued", task_model.wait_until <= now)
        .values(status="expired", active_owner_id=None, source=None, input_snapshot=None)
    )
    # Keep both locking reads in one round trip while holding the queue lock.
    active_task = select(task_model.id).where(task_model.active_owner_id == scope.owner_user_id)
    # Only the presence of the last allowed queue entry matters.
    last_slot = (
        select(task_model.id).where(task_model.status == "queued")
        .offset(max(0, queue_limit - 1)).limit(1)
    )
    active, occupied = (await db.execute(select(
        active_task.with_for_update().scalar_subquery(),
        last_slot.with_for_update().scalar_subquery(),
    ))).one()
    if active is not None:
        raise ClassroomTaskConflict("A classroom task is already active.")
    if queue_limit == 0 or occupied is not None:
        raise ClassroomQueueFull("The classroom task queue is full.")

    task = task_model(
        id=str(uuid4()),
        owner_user_id=scope.owner_user_id,
        workspace_id=scope.workspace_id,
        auth_session_id=scope.auth_session_id,
        authorization_version=scope.generation,
        active_owner_id=scope.owner_user_id,
        request_key=request_key,
        source=source,
        input_snapshot=inputs or None,
        input_hash=input_hash,
        profile_version=profile_version,
        source_hash=source_hash,
        status="queued",
        created_at=now,
        wait_until=now + timedelta(seconds=wait_seconds),
    )
    db.add(task)
    await db.flush()
    return task


async def get_classroom_task(
    db: AsyncSession, scope: SandboxScope, task_id: str
) -> SandboxClassroomTaskModel | None:
    task = SandboxClassroomTaskModel
    return await db.scalar(
        _owned_tasks(scope).where(task.id == task_id).options(defer(task.source), defer(task.input_snapshot))
    )


async def cancel_classroom_task(
    db: AsyncSession, scope: SandboxScope, task_id: str
) -> SandboxClassroomTaskModel | None:
    task = await db.scalar(
        _owned_tasks(scope).where(SandboxClassroomTaskModel.id == task_id).with_for_update()
    )
    if task is None:
        return None
    if task.status == "queued":
        task.status = "expired" if task.wait_until <= _utc_now() else "cancelled"
        task.active_owner_id = None
        task.source = None
        task.input_snapshot = None
    elif task.status in {"preparing", "running", "collecting", "recovering"}:
        task.status = "cancelling"
    await db.flush()
    return task


def classroom_task_status(task: SandboxClassroomTaskModel) -> str:
    if task.status == "queued" and task.wait_until <= _utc_now():
        return "expired"
    return task.status
