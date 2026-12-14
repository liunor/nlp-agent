"""Opt-in tests against a disposable migrated MySQL database."""

import asyncio
from datetime import UTC, datetime, timedelta
import os
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from server.infrastructure.mysql.models import SandboxClassroomTaskModel as Task, UserModel, WorkspaceModel
from server.sandbox.classroom_tasks import ClassroomTaskConflict, submit_classroom_task
from server.sandbox.classroom_worker import ClassroomWorker
from server.sandbox.contracts import SandboxScope
from server.sandbox.runner_client import HttpResidentRunner
from server.sandbox.runner_contracts import RunnerEvent, RunnerResult
from tests.load.fake_classroom_runner import FakeClassroomRunner


@pytest.mark.asyncio
async def test_mysql_submissions_and_two_workers_preserve_single_attempt():
    url = os.getenv("NOVA_CLASSROOM_TEST_MYSQL_URL")
    if not url:
        pytest.skip("requires a disposable migrated classroom MySQL database")
    parsed = make_url(url)
    if not parsed.database or not parsed.database.startswith("classroom_test_"):
        raise ValueError("Use a dedicated classroom_test_ database")
    engine = create_async_engine(url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    workspace = str(uuid4())
    users = [str(uuid4()) for _ in range(8)]
    now = datetime.now(UTC)
    scopes = [SandboxScope(user, "test-session", workspace, 1, now + timedelta(hours=1)) for user in users]
    token = "a" * 32
    simulator = FakeClassroomRunner(token, runner_id="mysql-runner", runner_epoch="test")
    simulator.scenarios["print(42)"] = (
        (RunnerEvent(1, "started"), RunnerEvent(2, "stdout", b"42\n")), RunnerResult(2, 0, "exited", ()),
    )
    runner = HttpResidentRunner(
        "https://runner.test", token, runner_id="mysql-runner", runner_epoch="test",
        transport=httpx.MockTransport(simulator.handle),
    )
    publications = []
    async def authorize(db, task):
        return True
    async def publish(db, task, result):
        publications.append(task.id)
    async def submit(scope, key):
        async with sessions.begin() as db:
            task = await submit_classroom_task(db, scope, source="print(42)", request_key=key, accepting_tasks=True)
            return task.id

    try:
        async with sessions.begin() as db:
            db.add(WorkspaceModel(id=workspace, slug=workspace, name="Disposable concurrency test"))
            await db.flush()
            db.add_all(UserModel(
                id=user, username=user, password_hash="not-a-login", display_name="Test student",
            ) for user in users)
        retries = await asyncio.gather(*(submit(scopes[0], "same-request") for _ in range(8)))
        assert len(set(retries)) == 1
        with pytest.raises(ClassroomTaskConflict):
            await submit(scopes[0], "second-request")
        await asyncio.gather(*(submit(scope, "first-request") for scope in scopes[1:]))
        workers = [
            ClassroomWorker(
                sessions, runner, runner_id="mysql-runner", runner_epoch="test",
                workspace_id=workspace, authorize=authorize, publish=publish, slots=2, budget=(500, 256, 32),
            ) for _ in range(2)
        ]
        await asyncio.gather(*(worker._claim_and_list(True) for worker in workers))
        async with sessions() as db:
            tasks = (await db.scalars(select(Task).where(Task.workspace_id == workspace))).all()
            assigned = [task for task in tasks if task.attempt_id]
            assert len(tasks) == 8 and len(assigned) == 1
            assert assigned[0].claim_epoch == 1
        for worker in workers:
            worker.budget = (1000, 512, 64)
        await asyncio.gather(*(worker.poll() for worker in workers))
        assert len(simulator.starts) == 2
        simulator.finished = True
        for _ in range(10):
            await asyncio.gather(*(worker.poll() for worker in workers))
            async with sessions() as db:
                tasks = (await db.scalars(select(Task).where(Task.workspace_id == workspace))).all()
                if all(task.status == "completed" and not task.result_ack_pending for task in tasks):
                    break
        assert len(publications) == len(set(publications)) == 8
        assert len(simulator.starts) == 8
        assert all(
            task.status == "completed" and task.claim_epoch == 1 and task.source is None
            and task.active_owner_id is None and not task.result_ack_pending for task in tasks
        )
    finally:
        # The caller owns and removes the entire disposable database container.
        await runner.close()
        await engine.dispose()
