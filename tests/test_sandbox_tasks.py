from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from server.infrastructure.mysql.models import SandboxTaskModel
from server.sandbox.contracts import SandboxScope
from server.sandbox.tasks import TaskConflict, TaskQueueFull, cancel_task, get_task, submit_task


@pytest.fixture
async def sessions():
    engine = create_async_engine("sqlite+aiosqlite://")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("CREATE TABLE nlp_sandbox_task_queue (id INTEGER PRIMARY KEY)"))
            await conn.execute(text("INSERT INTO nlp_sandbox_task_queue VALUES (1)"))
            await conn.execute(text("CREATE TABLE nlp_users (id TEXT PRIMARY KEY)"))
            await conn.execute(text("INSERT INTO nlp_users VALUES ('alice'), ('bob')"))
            await conn.execute(text("""
                CREATE TABLE nlp_sandbox_tasks (
                    id TEXT PRIMARY KEY, owner_user_id TEXT, workspace_id TEXT, auth_session_id TEXT,
                    active_owner_id TEXT UNIQUE, request_key TEXT, source TEXT, source_hash TEXT, input_files JSON, resource_profile TEXT, heavy_slot INTEGER UNIQUE, dispatched_at DATETIME,
                    authorization_version INTEGER, claim_id TEXT, claim_until DATETIME, peak_memory_bytes INTEGER,
                    cleanup_pending BOOLEAN, output_truncated BOOLEAN, queue_slot INTEGER UNIQUE, status TEXT, created_at DATETIME, wait_until DATETIME,
                    UNIQUE(owner_user_id, workspace_id, request_key))
            """))
        yield sessions
    finally:
        await engine.dispose()


async def test_queue_is_bounded_idempotent_and_workspace_scoped(sessions):
    now = datetime.now(UTC)
    alice = SandboxScope("alice", "session-a", "class-a", 1, now + timedelta(hours=1))
    bob = SandboxScope("bob", "session-b", "class-b", 1, now + timedelta(hours=1))
    other_workspace = SandboxScope("alice", "session-a", "class-b", 1, alice.lease_expires_at)

    async def submit(scope, key="request", source="print(1)"):
        async with sessions.begin() as db:
            return await submit_task(db, scope, request_key=key, source=source, queue_limit=1, wait_seconds=60)

    first = await submit(alice)
    assert (await submit(alice)).id == first.id
    with pytest.raises(TaskConflict):
        await submit(alice, source="print(2)")
    with pytest.raises(TaskConflict):
        await submit(other_workspace)
    with pytest.raises(TaskQueueFull):
        await submit(bob)
    async with sessions.begin() as db:
        assert await get_task(db, other_workspace, first.id) is None
        assert await cancel_task(db, bob, first.id) is None
        assert (await cancel_task(db, alice, first.id)).source is None
    assert (await submit(alice)).status == "cancelled"
    second = await submit(bob)
    async with sessions.begin() as db:
        await db.execute(update(SandboxTaskModel).where(SandboxTaskModel.id == second.id).values(
            wait_until=now.replace(tzinfo=None) - timedelta(seconds=1)))
    assert (await submit(alice, key="next")).status == "queued"
    assert (await submit(bob)).status == "expired"


@pytest.mark.parametrize("case,expected", [
    ("completed", "completed"), ("capacity", "queued"), ("cancel", "cancelled"),
    ("timeout", "timed_out"), ("revoked", "cancelled"), ("cleanup", "completed"),
    ("exit_error", "failed"),
])
async def test_worker_fences_execution_and_reclaims_the_container(sessions, monkeypatch, case, expected):
    from server.sandbox import classroom_worker
    from server.sandbox.events import SandboxEventStore

    events = SandboxEventStore()
    scope = SandboxScope("alice", "session-a", "class-a", 1, datetime.now(UTC) + timedelta(hours=1))
    async with sessions.begin() as db:
        task = await submit_task(db, scope, request_key="request", source="print(1)", queue_limit=1, wait_seconds=60)
    authorize = AsyncMock(return_value=case != "revoked")
    monkeypatch.setattr(classroom_worker, "_authorized", authorize)
    async def execute(runtime_id, source, output, **limits):
        assert runtime_id == "container" and source == "print(1)"
        await limits["on_start"]()
        await output("stdout", "1\n")
        if case == "timeout":
            raise TimeoutError
        if case == "cancel":
            async with sessions.begin() as db:
                await cancel_task(db, scope, task.id)
        return (1 if case == "exit_error" else 0), False

    manager = SimpleNamespace(prepare_classroom_runtime=AsyncMock(return_value=None if case == "capacity" else "container"))
    runtime = SimpleNamespace(execute_classroom_script=AsyncMock(side_effect=execute),
                              classroom_files=AsyncMock(return_value=[]), classroom_peak_memory=AsyncMock(return_value=1024),
                              remove_classroom_runtime=AsyncMock())
    worker = classroom_worker.ClassroomWorker(sessions, manager, runtime, events, "test")
    if case == "cleanup":
        runtime.remove_classroom_runtime.side_effect = RuntimeError("daemon unavailable")
        with pytest.raises(RuntimeError):
            await worker.run_one()
        async with sessions.begin() as db:
            current = await db.get(SandboxTaskModel, task.id)
            assert current.cleanup_pending and current.active_owner_id == "alice"
            current.claim_until = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1)
        runtime.remove_classroom_runtime.side_effect = None
        await worker.recover_one()
    else:
        await worker.run_one()
    async with sessions() as db:
        current = await db.get(SandboxTaskModel, task.id)
        assert current.status == expected
        assert not current.cleanup_pending
        if expected != "queued":
            assert current.active_owner_id is None and current.source is None
    if case not in {"capacity", "revoked"}:
        runtime.execute_classroom_script.assert_awaited_once()
        assert runtime.remove_classroom_runtime.await_count >= 1
        assert (await events.replay(task.id, user_id="alice"))[-1]["payload"]["text"] == "1\n"
