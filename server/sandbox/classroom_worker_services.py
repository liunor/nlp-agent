"""Database authorization, audit, and artifact delivery for classroom tasks."""

from base64 import b64encode
from datetime import UTC, datetime
from hashlib import sha256
from mimetypes import guess_type
from pathlib import Path, PurePosixPath

from sqlalchemy.ext.asyncio import AsyncSession

from configs.settings import settings
from server.infrastructure.mysql.models import SandboxClassroomTaskModel, SandboxExecutionModel, SessionModel
from server.rbac.service import rbac_service

from .artifact_persistence import persist_runtime_artifacts
from .contracts import SandboxScope
from .runner_contracts import RunnerFile, RunnerResult
from .service import sandbox_lifecycle_service


async def authorize_classroom_task(db: AsyncSession, task: SandboxClassroomTaskModel) -> bool:
    session = await db.get(SessionModel, task.auth_session_id)
    now = datetime.now(UTC).replace(tzinfo=None)
    if (
        session is None or session.user_id != task.owner_user_id or session.workspace_id != task.workspace_id
        or session.revoked_at is not None or session.expires_at <= now
        or session.authorization_version != task.authorization_version
    ):
        return False
    return await authorize_classroom_continuation(db, task)


async def authorize_classroom_continuation(db: AsyncSession, task: SandboxClassroomTaskModel) -> bool:
    """A running task outlives browser logout, but never account or workspace revocation."""
    try:
        principal = await rbac_service.principal_for_user_id(db, task.owner_user_id)
        principal.require_workspace(task.workspace_id)
    except PermissionError:
        return False
    return principal.authorization_version == task.authorization_version


def _artifact_payload(files: tuple[RunnerFile, ...]) -> list[dict[str, str]]:
    if len(files) > 16 or sum(len(file.content) for file in files) > 1_048_576:
        raise ValueError("Classroom Runner artifacts exceed the permitted size or count.")
    payload = []
    seen = set()
    for file in files:
        path = PurePosixPath(file.path)
        if (
            path.is_absolute() or not path.parts or ".." in path.parts
            or "\\" in file.path or ":" in file.path or "\0" in file.path
            or len(file.path) > 240 or path in seen or sha256(file.content).hexdigest() != file.sha256
        ):
            raise ValueError("Classroom Runner artifact manifest is invalid.")
        seen.add(path)
        payload.append({
            "name": path.as_posix(),
            "mime_type": guess_type(path.name)[0] or "application/octet-stream",
            "content_b64": b64encode(file.content).decode("ascii"),
        })
    return payload


async def publish_classroom_result(
    db: AsyncSession, task: SandboxClassroomTaskModel, result: RunnerResult
) -> None:
    started_at = (task.output or {}).get("started_at")
    if not started_at:
        return
    scope = SandboxScope(
        owner_user_id=task.owner_user_id, auth_session_id=task.auth_session_id,
        workspace_id=task.workspace_id, generation=task.authorization_version,
        lease_expires_at=task.attempt_deadline or task.wait_until,
    )
    environment = await sandbox_lifecycle_service.ensure_environment(db, scope)
    db.add(SandboxExecutionModel(
        id=task.id, request_id=f"classroom:{task.id}", environment_id=environment.id,
        owner_user_id=task.owner_user_id, workspace_id=task.workspace_id, actor_type="browser",
        code_hash=task.source_hash, status=task.status, generation=task.authorization_version,
        started_at=datetime.fromisoformat(started_at), completed_at=datetime.now(UTC).replace(tzinfo=None),
        exit_reason=task.exit_reason or result.reason, resource_summary_json={"peak_memory_bytes": result.peak_memory_bytes},
    ))
    await db.flush()
    if task.status != "completed" or not result.artifacts:
        return
    store_root = settings.NLP_AGENT_SANDBOX_ARTIFACT_STORE_ROOT.strip()
    if not store_root:
        raise RuntimeError("Classroom artifact storage is unavailable.")
    artifacts = persist_runtime_artifacts(
        db=db, execution_id=task.id, owner_user_id=task.owner_user_id,
        payload=_artifact_payload(result.artifacts), store_root=Path(store_root),
        ttl_seconds=settings.NLP_AGENT_SANDBOX_ARTIFACT_TTL_S,
    )
    task.artifact_ids = [artifact.id for artifact in artifacts]
