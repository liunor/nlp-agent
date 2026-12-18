import asyncio
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from core.identity import AuthenticatedPrincipal
from configs.settings import settings
from server.auth.dependencies import get_current_principal, get_database_session_claims, get_write_access
from server.infrastructure.mysql.models import SandboxClassroomQueueModel, SandboxClassroomTaskModel
from server.rbac.service import rbac_service
from server.sandbox.classroom_worker import ClassroomWorker
from server.sandbox.classroom_tasks import ClassroomQueueFull, ClassroomTaskConflict, ClassroomUnavailable, submit_classroom_task
from server.sandbox.contracts import SandboxScope
from server.sandbox.classroom_worker_services import publish_classroom_result
from server.sandbox.controller import router
from server.sandbox.runner_client import HttpResidentRunner
from server.sandbox.runner_contracts import RunnerAttempt, RunnerAttemptStatus, RunnerEvent, RunnerFile, RunnerResult, RunnerSnapshot
from tests.load.fake_classroom_runner import FakeClassroomRunner
from server.sandbox.service import sandbox_lifecycle_service
from server.web.database_auth import DatabaseSessionClaims


@pytest.mark.asyncio
@pytest.mark.parametrize("supports_sync", [False, True])
async def test_unchanged_running_attempt_checks_auth_without_write_transaction(supports_sync):
    sessions = MagicMock()
    runner = AsyncMock()
    runner.supports_sync = supports_sync
    runner.status.return_value = RunnerAttemptStatus("running", False)
    runner.events.return_value = ()
    runner.sync.return_value = RunnerSnapshot(runner.status.return_value)
    allow = AsyncMock(return_value=True)
    worker = ClassroomWorker(sessions, runner, runner_id="runner", runner_epoch="boot", authorize=allow)
    worker._task = AsyncMock(return_value=SimpleNamespace(
        result_ack_pending=False, owner_user_id="student", workspace_id="classroom", profile_version="python-base",
        status="running", attempt_deadline=datetime.now(UTC).replace(tzinfo=None) + timedelta(minutes=1),
        start_requested=True, output={"sequence": 1},
    ))

    await worker._reconcile(RunnerAttempt("task", "attempt", 1, "runner", "boot"))

    allow.assert_awaited_once()
    sessions.begin.assert_not_called()
    runner.acknowledge_result.assert_not_awaited()


@pytest.mark.asyncio
async def test_pending_ack_does_not_hold_the_only_execution_slot():
    worker = ClassroomWorker(MagicMock(), AsyncMock(), runner_id="runner", runner_epoch="boot", slots=1)
    first, second = [RunnerAttempt(key, key, 1, "runner", "boot") for key in ("first", "second")]
    acknowledging, release = asyncio.Event(), asyncio.Event()

    async def acknowledge(attempt):
        assert attempt == first
        acknowledging.set()
        await release.wait()

    worker._sync_attempt = AsyncMock(side_effect=[True, False])
    worker._acknowledge = acknowledge
    previous = asyncio.create_task(worker._reconcile(first))
    try:
        async with asyncio.timeout(1):
            await acknowledging.wait()
            await worker._reconcile(second)
            assert not previous.done()
    finally:
        release.set()
        await previous


@pytest.mark.asyncio
async def test_worker_wake_updates_other_slot_while_one_attempt_is_busy():
    worker = ClassroomWorker(MagicMock(), AsyncMock(), runner_id="runner", runner_epoch="boot")
    slow, fast = [RunnerAttempt(key, key, 1, "runner", "boot") for key in ("slow", "fast")]
    worker._claim_and_list = AsyncMock(return_value=[slow, fast])
    started, updated = asyncio.Event(), asyncio.Event()
    calls = []

    async def reconcile(attempt):
        calls.append(attempt)
        if attempt == slow:
            await asyncio.Event().wait()
        elif calls.count(fast) == 1:
            started.set()
        else:
            updated.set()

    worker._reconcile = reconcile
    loop = asyncio.create_task(worker.run())
    try:
        await asyncio.wait_for(started.wait(), 1)
        worker.wake()
        await asyncio.wait_for(updated.wait(), 0.3)
        assert calls.count(slow) == 1
    finally:
        loop.cancel()
        await asyncio.gather(loop, return_exceptions=True)
    assert not worker._inflight and not worker.accepting_tasks


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["logout", "expiry", "disabled", "revoke_all", "workspace", "before_publish"])
@pytest.mark.parametrize("aggregate", [False, True])
async def test_classroom_authorization_across_start_and_publication(monkeypatch, change, aggregate):
    now = datetime.now(UTC).replace(tzinfo=None)
    session = SimpleNamespace(
        user_id="student", workspace_id="classroom", authorization_version=1,
        revoked_at=None, expires_at=now + timedelta(hours=1),
    )
    principal = AuthenticatedPrincipal(user_id="student", workspace_ids={"classroom"}, authorization_version=1)
    resolve = AsyncMock(return_value=principal)
    monkeypatch.setattr(rbac_service, "principal_for_user_id", resolve)
    task = SandboxClassroomTaskModel(
        id="task", owner_user_id="student", workspace_id="classroom", auth_session_id="session",
        authorization_version=1, attempt_id="attempt", claim_epoch=1, runner_id="runner", runner_epoch="boot",
        status="preparing", wait_until=now + timedelta(minutes=1), attempt_deadline=now + timedelta(seconds=30),
        source="print(42)", start_requested=False, result_ack_pending=False,
    )
    db = SimpleNamespace(get=AsyncMock(return_value=session), scalar=AsyncMock(return_value=task))
    factory = MagicMock()
    factory.return_value.__aenter__.return_value = db
    factory.begin.return_value.__aenter__.return_value = db
    runner = AsyncMock()
    runner.supports_sync = aggregate
    runner.status.return_value = None
    runner.sync.return_value = RunnerSnapshot(None)
    publish = AsyncMock()
    worker = ClassroomWorker(factory, runner, runner_id="runner", runner_epoch="boot", publish=publish)
    attempt = worker._attempt(task)
    await worker._reconcile(attempt)
    runner.start.assert_awaited_once()
    deadline = task.attempt_deadline
    if change == "expiry":
        session.expires_at = now
    else:
        session.revoked_at = now
    if change == "disabled":
        resolve.side_effect = PermissionError("inactive user")
    elif change == "revoke_all":
        resolve.return_value = principal.model_copy(update={"authorization_version": 2})
    elif change == "workspace":
        resolve.return_value = principal.model_copy(update={"workspace_ids": frozenset()})

    runner.status.return_value = RunnerAttemptStatus("running", False)
    runner.events.return_value = (RunnerEvent(1, "started"),)
    runner.sync.return_value = RunnerSnapshot(runner.status.return_value, runner.events.return_value)
    await worker._reconcile(attempt)
    if change in {"disabled", "revoke_all", "workspace"}:
        runner.cancel.assert_awaited_once_with(attempt)
        assert task.status == "cancelling"
    else:
        runner.cancel.assert_not_awaited()
        assert task.status == "running"
    assert task.attempt_deadline == deadline
    if change == "before_publish":
        resolve.side_effect = [principal, PermissionError("inactive user")]
    runner.status.return_value = RunnerAttemptStatus("finished", True)
    runner.events.return_value = (RunnerEvent(2, "stdout", b"42"),)
    runner.result.return_value = RunnerResult(2, 0, "exited", ())
    runner.sync.return_value = RunnerSnapshot(
        runner.status.return_value, runner.events.return_value, runner.result.return_value,
    )
    await worker._reconcile(attempt)
    if change in {"logout", "expiry"}:
        assert task.status == "completed" and task.output["stdout"] == "42"
    else:
        assert task.status == "cancelled" and task.output is None
    runner.acknowledge_result.assert_awaited_once_with(attempt)
    if aggregate:
        runner.status.assert_not_awaited()
        runner.events.assert_not_awaited()
        runner.result.assert_not_awaited()
        assert runner.sync.await_count == 3
    else:
        runner.sync.assert_not_awaited()
    runner.start.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("expired", [True, False])
async def test_classroom_start_retry_requires_live_session(expired):
    now = datetime.now(UTC).replace(tzinfo=None)
    session = SimpleNamespace(
        user_id="student", workspace_id="classroom", authorization_version=1,
        revoked_at=None if expired else now, expires_at=now if expired else now + timedelta(hours=1),
    )
    task = SandboxClassroomTaskModel(
        id="task", owner_user_id="student", workspace_id="classroom", auth_session_id="session",
        authorization_version=1, attempt_id="attempt", claim_epoch=1, status="preparing",
        wait_until=now + timedelta(minutes=1), source="print(42)", start_requested=True,
    )
    factory = MagicMock()
    factory.begin.return_value.__aenter__.return_value = SimpleNamespace(
        get=AsyncMock(return_value=session), scalar=AsyncMock(return_value=task),
    )
    worker = ClassroomWorker(factory, AsyncMock(), runner_id="runner", runner_epoch="boot")
    assert await worker._prepare_start(worker._attempt(task)) is None
    assert task.status == "cancelling"


def _classroom_engine():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")

    @event.listens_for(engine.sync_engine, "connect")
    def register_ascii_collation(connection, _record):
        connection.run_async(
            lambda driver: driver._execute(
                driver._conn.create_collation, "ascii_bin", lambda left, right: (left > right) - (left < right)
            )
        )

    return engine


@pytest.mark.asyncio
async def test_submission_queue_boundary_and_active_owner_priority():
    engine = _classroom_engine()
    try:
        async with engine.begin() as connection:
            await connection.run_sync(SandboxClassroomQueueModel.__table__.create)
            await connection.run_sync(SandboxClassroomTaskModel.__table__.create)
        async with async_sessionmaker(engine).begin() as db:
            async def submit(owner, key="key", limit=2):
                scope = SandboxScope(
                    owner_user_id=owner, workspace_id="classroom", auth_session_id="session",
                    generation=1, lease_expires_at=datetime.now(UTC) + timedelta(hours=1),
                )
                return await submit_classroom_task(
                    db, scope, source="print(1)", request_key=key, accepting_tasks=True, queue_limit=limit,
                )

            with pytest.raises(ClassroomUnavailable):
                await submit("first")
            db.add(SandboxClassroomQueueModel(id=1))
            await db.flush()
            with pytest.raises(ClassroomQueueFull):
                await submit("first", limit=0)
            first = await submit("first")
            second = await submit("second")
            assert first.id != second.id
            assert (await submit("first")).id == first.id
            with pytest.raises(ClassroomTaskConflict):
                await submit("first", key="other")
            with pytest.raises(ClassroomQueueFull):
                await submit("third")
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_classroom_task_http_lifecycle(caplog):
    caplog.set_level("INFO", logger="server.sandbox")
    engine = _classroom_engine()
    factory = async_sessionmaker(engine)
    app = FastAPI()
    app.include_router(router)
    app.state.gateway = SimpleNamespace(authorization_session_factory=factory)
    claims = DatabaseSessionClaims(
        "student", "classroom", "session", "token", "csrf", datetime.now(UTC) + timedelta(hours=1), 1
    )

    def principal():
        return AuthenticatedPrincipal(user_id=claims.user_id, workspace_ids=frozenset({claims.workspace_id}))

    app.dependency_overrides[get_current_principal] = principal
    app.dependency_overrides[get_database_session_claims] = lambda: claims
    app.dependency_overrides[get_write_access] = lambda: claims
    token = "a" * 32
    simulator = FakeClassroomRunner(token, runner_id="runner", runner_epoch="boot-1")
    runner = HttpResidentRunner(
        "https://runner.example", token, runner_id="runner", runner_epoch="boot-1",
        transport=httpx.MockTransport(simulator.handle),
    )
    try:
        async with engine.begin() as connection:
            await connection.run_sync(SandboxClassroomQueueModel.__table__.create)
            await connection.run_sync(SandboxClassroomTaskModel.__table__.create)
        async with factory.begin() as db:
            db.add(SandboxClassroomQueueModel(id=1))

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            endpoint = "/api/v1/sandbox/tasks"
            mode_endpoint = "/api/v1/sandbox/classroom-mode"
            submission = {"request_key": "request-1", "source": "print(42)"}
            assert (await client.get(mode_endpoint)).json() == {"enabled": False, "accepting_tasks": False}
            assert (await client.post(endpoint, json=submission)).status_code == 503

            wake = MagicMock()
            app.state.classroom_task_worker = SimpleNamespace(accepting_tasks=True, wake=wake)
            assert (await client.get(mode_endpoint)).json() == {"enabled": True, "accepting_tasks": True}
            app.state.classroom_task_worker.workspace_id = "different-classroom"
            assert (await client.get(mode_endpoint)).json() == {"enabled": False, "accepting_tasks": False}
            assert (await client.post(endpoint, json=submission)).status_code == 503
            app.state.classroom_task_worker.workspace_id = claims.workspace_id
            file = {"path": "sample.csv", "sha256": sha256(b"42").hexdigest(), "content_b64": "NDI="}
            submission["inputs"] = [file]
            for invalid in [[dict(file, path="../x")], [dict(file, sha256="0" * 64)], [file, file]]:
                assert (await client.post(endpoint, json={**submission, "inputs": invalid})).status_code == 422
            created = await client.post(endpoint, json=submission)
            wake.assert_called_once_with()
            assert (await client.post(endpoint, json={**submission, "inputs": []})).status_code == 409
            assert created.status_code == 202
            task = created.json()
            assert task["status"] == "queued"
            assert f"classroom submit task={task['task_id']}" in caplog.text
            assert "queue_lookup_ms=" in caplog.text and "commit_ms=" in caplog.text
            assert "NDI=" not in caplog.text
            assert "source" not in task
            task_url = f"{endpoint}/{task['task_id']}"
            assert (await client.post(endpoint, json={**submission, "request_key": "request-2"})).status_code == 409
            assert (await client.post(endpoint, json={**submission, "source": "print(0)"})).status_code == 409

            app.state.classroom_task_worker.accepting_tasks = False
            assert (await client.get(mode_endpoint)).json() == {"enabled": True, "accepting_tasks": False}
            assert (await client.post(endpoint, json=submission)).json() == task
            assert (await client.get(task_url)).json() == task

            owner_claims = claims
            claims = DatabaseSessionClaims(
                "other-student", claims.workspace_id, "session-2", "token", "csrf", claims.expires_at, 1
            )
            assert (await client.get(task_url)).status_code == 404
            assert (await client.post(f"{task_url}/cancel")).status_code == 404
            claims = owner_claims
            cancelled = await client.post(f"{task_url}/cancel")
            wake.assert_called_with(task["task_id"])
            assert cancelled.status_code == 200
            assert cancelled.json()["status"] == "cancelled"
            assert (await client.post(f"{task_url}/cancel")).json() == cancelled.json()

            app.state.classroom_task_worker.accepting_tasks = True
            output = "课堂".encode()
            simulator.scenarios[submission["source"]] = (
                (RunnerEvent(1, "started"), RunnerEvent(2, "stdout", output[:2]), RunnerEvent(3, "stdout", output[2:])),
                RunnerResult(3, 0, "exited", (), peak_memory_bytes=2048),
            )
            simulator.drop_start_response = True
            simulator.drop_ack_response = True
            publications = []

            async def authorize(_db, _task):
                return True

            async def publish(_db, task, result):
                publications.append((task.status, result.exit_code))
                task.artifact_ids = ["example-artifact"]

            worker = ClassroomWorker(
                factory, runner, runner_id="runner", runner_epoch="boot-1", authorize=authorize, publish=publish
            )
            app.state.classroom_task_worker = worker
            await worker.poll()
            second = await client.post(endpoint, json={**submission, "request_key": "request-2"})
            assert second.status_code == 202
            second_url = f"{endpoint}/{second.json()['task_id']}"
            with pytest.raises(ExceptionGroup, match="Classroom task reconciliation failed"):
                await worker.poll()
            assert not worker.accepting_tasks

            assert simulator.last_inputs == [file]
            replacement = ClassroomWorker(factory, runner, runner_id="runner", runner_epoch="boot-2")
            await replacement.poll()
            assert replacement.quarantined and not replacement.accepting_tasks
            # A fresh controller recovers the same Runner attempt after the lost response.
            worker = ClassroomWorker(
                factory, runner, runner_id="runner", runner_epoch="boot-1", authorize=authorize, publish=publish
            )
            changed = MagicMock()
            worker.on_change = changed
            app.state.classroom_task_worker = worker
            await worker.poll()
            assert (await client.get(second_url)).json()["status"] == "running"
            changed.assert_called_once_with(claims.user_id, claims.workspace_id, second.json()["task_id"])
            await worker.poll()
            assert changed.call_count == 1
            simulator.finished = True
            with pytest.raises(ExceptionGroup, match="Classroom task reconciliation failed"):
                await worker.poll()
            finished = (await client.get(second_url)).json()
            assert changed.call_count == 2
            assert finished["status"] == "completed"
            assert finished["stdout"] == "课堂"
            assert finished["artifact_ids"] == ["example-artifact"]
            assert finished["started_at"]
            assert finished["cleanup_confirmed"]
            assert finished["peak_memory_bytes"] == 2048
            assert simulator.starts == ["print(42)"]
            assert publications == [("completed", 0)]
            await worker.poll()
            assert publications == [("completed", 0)]
            assert len(simulator.acknowledged) == 1

            simulator.finished = False
            third = await client.post(endpoint, json={**submission, "request_key": "request-3"})
            assert third.status_code == 202
            third_url = f"{endpoint}/{third.json()['task_id']}"
            await worker.poll()
            await worker.poll()
            assert (await client.get(third_url)).json()["status"] == "running"
            assert (await client.post(f"{third_url}/cancel")).json()["status"] == "cancelling"
            await worker.poll()
            third_result = (await client.get(third_url)).json()
            assert third_result["status"] == "cancelled"
            assert third_result["cleanup_confirmed"]
            assert len(simulator.acknowledged) == 2

            fourth = await client.post(endpoint, json={**submission, "request_key": "request-4"})
            fourth_id = fourth.json()["task_id"]
            await worker.poll()
            await worker.poll()
            async with factory.begin() as db:
                overdue = await db.get(SandboxClassroomTaskModel, fourth_id)
                overdue.attempt_deadline = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1)
            await worker.poll()
            timeout_result = (await client.get(f"{endpoint}/{fourth_id}")).json()
            assert timeout_result["status"] == "timed_out"
            assert timeout_result["cleanup_confirmed"]
            assert len(simulator.acknowledged) == 3

            # Drain stops admission but continues dispatch of accepted work.
            worker.profile_version = "python-heavy"
            fifth = await client.post(endpoint, json={**submission, "request_key": "request-5"})
            assert fifth.status_code == 202
            worker.drain = True
            await worker.poll()
            assert not worker.accepting_tasks
            async with factory() as db:
                assigned = await db.get(SandboxClassroomTaskModel, fifth.json()["task_id"])
                assert assigned.claim_epoch == 1 and assigned.profile_version == "python-heavy"
            assert (await client.post(endpoint, json={**submission,"request_key":"request-6"})).status_code == 503
            simulator.finished = True
            await worker.poll()
            assert len(simulator.acknowledged) == 4
        async with factory() as db:
            stored = await db.get(SandboxClassroomTaskModel, task["task_id"])
            assert stored.source is None and stored.input_snapshot is None
            assert stored.active_owner_id is None
    finally:
        await runner.close()
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["completed", "cancelled"])
async def test_classroom_publication_uses_sandbox_audit_and_artifact_store(tmp_path, monkeypatch, status):
    monkeypatch.setattr(settings, "NLP_AGENT_SANDBOX_ARTIFACT_STORE_ROOT", str(tmp_path))
    ensure_environment = AsyncMock(return_value=SimpleNamespace(id="environment"))
    monkeypatch.setattr(sandbox_lifecycle_service, "ensure_environment", ensure_environment)
    records = []
    db = SimpleNamespace(add=records.append, flush=AsyncMock())
    task = SandboxClassroomTaskModel(
        id="task", owner_user_id="student", workspace_id="classroom", auth_session_id="session",
        authorization_version=1, wait_until=datetime.now(UTC).replace(tzinfo=None),
        status=status, source_hash="source-hash", output={"started_at": "2026-12-11T01:00:00"},
    )
    file = b"student,grade\n1,100\n"
    result = RunnerResult(1, 0, "exited", (RunnerFile("report.csv", sha256(file).hexdigest(), file),))
    await publish_classroom_result(db, task, result)
    if status == "cancelled":
        assert [record.__tablename__ for record in records] == ["nlp_sandbox_executions"]
        assert records[0].status == "cancelled"
        assert not task.artifact_ids and not list(tmp_path.iterdir())
        return
    assert [record.__tablename__ for record in records] == ["nlp_sandbox_executions", "nlp_sandbox_artifacts"]
    assert records[0].lease_id is None
    assert records[1].execution_id == task.id
    assert task.artifact_ids == [records[1].id]
    assert (tmp_path / records[1].locator).read_bytes() == file
