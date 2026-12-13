"""Short database transactions for classroom submissions."""

from base64 import b64decode
import json
import re
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from server.infrastructure.mysql.models import SandboxClassroomQueueModel, SandboxClassroomTaskModel

from .contracts import SandboxScope
from .runner_contracts import RunnerFile


def decode_inputs(snapshot: list[dict]) -> tuple[RunnerFile, ...]:
    files = []
    names = set()
    total = 0
    if len(snapshot) > 16:
        raise ValueError("Too many input files.")
    for item in snapshot:
        path = item["path"]
        if not re.fullmatch(r"[\w -][\w .-]{0,127}", path) or path.endswith((" ", ".")) or path.casefold() in names:
            raise ValueError("Invalid or duplicate input filename.")
        names.add(path.casefold())
        if len(item["content_b64"]) > 1_398_104:
            raise ValueError("Oversized input.")
        data = b64decode(item["content_b64"], validate=True)
        total += len(data)
        if total > 1_048_576 or sha256(data).hexdigest() != item["sha256"]:
            raise ValueError("Invalid classroom input size or digest.")
        files.append(RunnerFile(path, item["sha256"], data))
    return tuple(files)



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
    queue_limit: int = 40,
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
    queue_row = await db.get(SandboxClassroomQueueModel, 1, with_for_update=True)
    if queue_row is None:
        raise ClassroomUnavailable("Classroom task storage is unavailable.")
    existing = await db.scalar(_owned_tasks(scope).where(task_model.request_key == request_key).with_for_update())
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
    active = await db.scalar(
        select(task_model.id).where(task_model.active_owner_id == scope.owner_user_id).with_for_update()
    )
    if active is not None:
        raise ClassroomTaskConflict("A classroom task is already active.")
    waiting = await db.scalars(
        select(task_model.id).where(task_model.status == "queued").limit(queue_limit).with_for_update()
    )
    if len(waiting.all()) == queue_limit:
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
    return await db.scalar(_owned_tasks(scope).where(SandboxClassroomTaskModel.id == task_id))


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
