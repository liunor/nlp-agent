"""Opt-in MySQL + Docker reconciliation proof used by the Linux CI gate."""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from scripts.benchmark_sandbox_startup import manager_claim_probe_image

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_SANDBOX_DOCKER_MANAGER_INTEGRATION") != "1",
    reason="Docker manager integration is enabled in CI only",
)
DOCKER_COMMAND_TIMEOUT_SECONDS = 120
TEST_IMAGE = manager_claim_probe_image()


@pytest.fixture(autouse=True)
async def _close_global_telemetry_after_test():
    """Stop the Manager's process-wide writer before pytest closes its loop."""
    yield
    from core.observability.runtime import global_telemetry

    await global_telemetry.close()


def _docker_runtime_args() -> list[str]:
    runtime = os.getenv("NLP_AGENT_DOCKER_RUNTIME")
    return [] if not runtime else ["--runtime", runtime]


def _run_docker(args: list[str], *, timeout: int) -> subprocess.CompletedProcess[str]:
    """Run Docker in its own process group so timeout cleanup cannot deadlock pytest."""
    process = subprocess.Popen(
        ["docker", *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=os.name != "nt",
    )
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        if os.name != "nt":
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()
        try:
            stdout, stderr = process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            stdout, stderr = process.communicate()
        raise
    return subprocess.CompletedProcess(["docker", *args], process.returncode, stdout, stderr)


def _remove_container(name: str) -> None:
    try:
        _run_docker(["rm", "--force", name], timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        # Cleanup is best effort; the runner is ephemeral and the test result
        # from the operation itself remains authoritative.
        pass


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("NLP_AGENT_DOCKER_RUNTIME") != "runsc", reason="requires the real runsc runtime image")
async def test_real_scratch_obeys_host_guard_and_survives_concurrent_reconcile(monkeypatch, tmp_path) -> None:
    """Use actual MySQL, runsc, cancellation-safe flock and Docker --rm."""
    from unittest.mock import AsyncMock

    from configs.settings import settings
    from server.infrastructure.mysql import DatabaseConfig, create_engine, create_session_factory
    from server.sandbox.docker_runtime import DockerRuntimeAdapter, DockerRuntimeConfig
    from server.sandbox.manager import WarmPoolManager

    namespace = "scratch-admission-" + uuid4().hex[:12]
    inspected = _run_docker(["image", "inspect", TEST_IMAGE, "--format", "{{.Id}}"], timeout=30)
    assert inspected.returncode == 0
    adapter = DockerRuntimeAdapter(DockerRuntimeConfig(
        image=inspected.stdout.strip(), allow_local_image_id=True, namespace=namespace, memory="512m",
    ))
    monkeypatch.setattr(settings, "NLP_AGENT_SANDBOX_HOST_LOCK_FILE", str(tmp_path / "host.lock"))
    monkeypatch.setattr(settings, "NLP_AGENT_SANDBOX_HOST_MEMORY_RESERVE_MB", 256)
    monkeypatch.setattr(settings, "NLP_AGENT_SANDBOX_HOST_DISK_RESERVE_GB", 1)
    monkeypatch.setattr(settings, "NLP_AGENT_SANDBOX_HOST_RUNTIME_TOTAL_MAX", 16)
    monkeypatch.setattr(settings, "NLP_AGENT_SANDBOX_RUNTIME_TOTAL_MAX", 4)
    engine = create_engine(DatabaseConfig(os.environ["NLP_AGENT_DATABASE_URL"], pool_size=2, max_overflow=0))
    manager = WarmPoolManager(session_factory=create_session_factory(engine), docker=adapter,
                              resource_profile_id=namespace, ready_target=0, require_host_lock=True)
    tasks = []
    try:
        scratch = asyncio.create_task(manager.run_scratch(source="import time\ntime.sleep(2)\nprint('SCRATCH_OK')"))
        tasks.append(scratch)
        deadline = asyncio.get_running_loop().time() + 12
        while not await adapter.managed_runtime_ids():
            assert not scratch.done(), "scratch must reach a real, live container"
            assert asyncio.get_running_loop().time() < deadline
            await asyncio.sleep(0.05)
        reconciliation = asyncio.create_task(manager.reconcile())
        tasks.append(reconciliation)
        await asyncio.sleep(0.1)
        assert not reconciliation.done(), "reconcile must wait for the scratch host reservation"
        result, actions = await asyncio.gather(scratch, reconciliation)
        assert result["status"] == "completed" and result["stdout"].strip() == "SCRATCH_OK"
        assert not actions.destroy_orphans, "a live scratch must never be selected as an orphan"
        assert not await adapter.managed_runtime_ids(), "--rm must release the slot"
        monkeypatch.setattr(
            manager, "_host_capacity_blocker",
            AsyncMock(return_value=("sandbox_host_disk_reserve", 14, 15)),
        )
        with pytest.raises(RuntimeError, match="disk space"):
            await manager.run_scratch(source="print('must not start')")
        assert not await adapter.managed_runtime_ids()
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for identifier in await adapter.managed_runtime_ids():
            _remove_container(identifier)
        await engine.dispose()


@pytest.mark.asyncio
async def test_manager_destroys_unregistered_managed_container() -> None:
    from server.infrastructure.mysql import DatabaseConfig, create_engine, create_session_factory
    from server.sandbox.docker_runtime import DockerRuntimeAdapter, DockerRuntimeConfig
    from server.sandbox.manager import WarmPoolManager

    name = f"nova-manager-orphan-{uuid4().hex}"
    engine = create_engine(DatabaseConfig(os.environ["NLP_AGENT_DATABASE_URL"], pool_size=1, max_overflow=0))
    try:
        container = _run_docker(
            ["run", "--detach", "--name", name, "--label", "nova.sandbox.managed=local", "--label", "nova.sandbox.namespace=local", *_docker_runtime_args(), TEST_IMAGE, "sleep", "300"],
            timeout=DOCKER_COMMAND_TIMEOUT_SECONDS,
        )
        if container.returncode != 0:
            raise subprocess.CalledProcessError(container.returncode, container.args, container.stdout, container.stderr)
        container_id = container.stdout.strip()
        assert container_id
        manager = WarmPoolManager(
            session_factory=create_session_factory(engine),
            docker=DockerRuntimeAdapter(DockerRuntimeConfig(image="alpine@sha256:" + "0" * 64)),
            resource_profile_id="python-base",
            ready_target=0,
        )
        actions = await manager.reconcile()
        assert container_id in actions.destroy_orphans
        remaining = _run_docker(["inspect", name], timeout=30)
        assert remaining.returncode != 0
    finally:
        _remove_container(name)
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "lifecycle_state",
    ("logout", "revoke", "ttl", "disabled", "authorization_changed", "lease_expired", "deleted"),
)
async def test_manager_rejects_and_reclaims_runtime_after_auth_lifecycle_change(lifecycle_state: str) -> None:
    from sqlalchemy import select

    from server.infrastructure.mysql import DatabaseConfig, create_engine, create_session_factory
    from server.infrastructure.mysql.models import (
        SandboxEnvironmentModel, SandboxLeaseModel, SandboxRuntimeInstanceModel, SessionModel, WorkspaceMemberModel,
    )
    from server.sandbox.docker_runtime import DockerRuntimeAdapter, DockerRuntimeConfig
    from server.sandbox.contracts import SandboxScope
    from server.sandbox.manager import WarmPoolManager
    from server.web.database_auth import DatabaseSessionAuth
    from server.user.schemas import UserCreate
    from server.user.service import UserService

    name = f"nova-manager-revoked-{uuid4().hex}"
    engine = create_engine(DatabaseConfig(os.environ["NLP_AGENT_DATABASE_URL"], pool_size=1, max_overflow=0))
    factory = create_session_factory(engine)
    now = datetime.now(UTC).replace(tzinfo=None)
    try:
        container = _run_docker(
            ["run", "--detach", "--name", name, "--label", "nova.sandbox.managed=local", "--label", "nova.sandbox.namespace=local", *_docker_runtime_args(), TEST_IMAGE, "sleep", "300"],
            timeout=DOCKER_COMMAND_TIMEOUT_SECONDS,
        )
        if container.returncode != 0:
            raise subprocess.CalledProcessError(container.returncode, container.args, container.stdout, container.stderr)
        container_id = container.stdout.strip()
        assert container_id
        async with factory.begin() as session:
            user = await UserService(session).create_user(
                UserCreate(username=f"reconcile{uuid4().hex[:10]}", display_name="Reconcile", password="InitialPw0rd1")
            )
            workspace_id = await session.scalar(select(WorkspaceMemberModel.workspace_id).where(WorkspaceMemberModel.user_id == user.id))
            session_id = str(uuid4())
            environment_id = str(uuid4())
            runtime_id = str(uuid4())
            lease_id = str(uuid4())
            session_expires_at = now + timedelta(hours=1)
            lease_expires_at = now + timedelta(hours=1)
            session.add(SessionModel(
                id=session_id, user_id=user.id, workspace_id=workspace_id,
                token_hash=f"token-{session_id}", csrf_hash=f"csrf-{session_id}",
                authorization_version=user.authorization_version, expires_at=session_expires_at,
                revoked_at=None,
            ))
            session.add(SandboxEnvironmentModel(id=environment_id, owner_user_id=user.id, workspace_id=workspace_id, generation=1))
            session.add(SandboxRuntimeInstanceModel(
                id=runtime_id, environment_id=environment_id, external_runtime_id=container_id,
                runtime_kind="docker", state="assigned", generation=1,
            ))
            await session.flush()
            session.add(SandboxLeaseModel(
                id=lease_id, environment_id=environment_id, user_id=user.id,
                auth_session_id=session_id, runtime_instance_id=runtime_id, workspace_id=workspace_id,
                generation=1, state="active", expires_at=lease_expires_at,
            ))
        if lifecycle_state == "logout":
            await DatabaseSessionAuth().revoke_session_id(factory, user_id=user.id, session_id=session_id)
        elif lifecycle_state == "revoke":
            async with factory.begin() as session:
                await UserService(session).revoke_user_sessions(user.id, actor_user_id="phase3-test-admin")
        elif lifecycle_state == "disabled":
            async with factory.begin() as session:
                await UserService(session).update_user_status(user.id, "disabled", actor_user_id="phase3-test-admin")
        elif lifecycle_state == "authorization_changed":
            async with factory.begin() as session:
                await UserService(session).change_password(user.id, "ChangedPw0rd2")
        elif lifecycle_state == "deleted":
            async with factory.begin() as session:
                await UserService(session).soft_delete_user(user.id, actor_user_id="phase3-test-admin")
        elif lifecycle_state == "ttl":
            async with factory.begin() as session:
                auth_session = await session.get(SessionModel, session_id, with_for_update=True)
                assert auth_session is not None
                auth_session.expires_at = now - timedelta(seconds=1)
        elif lifecycle_state == "lease_expired":
            async with factory.begin() as session:
                lease = await session.get(SandboxLeaseModel, lease_id, with_for_update=True)
                assert lease is not None
                lease.expires_at = now - timedelta(seconds=1)
        manager = WarmPoolManager(
            session_factory=factory,
            docker=DockerRuntimeAdapter(DockerRuntimeConfig(image="alpine@sha256:" + "0" * 64)),
            resource_profile_id="python-base",
            ready_target=0,
        )
        scope = SandboxScope(
            owner_user_id=user.id,
            auth_session_id=session_id,
            workspace_id=workspace_id,
            generation=1,
            lease_expires_at=now + timedelta(hours=1),
        )
        with pytest.raises(PermissionError):
            await manager.execute_claimed(
                scope,
                lease_id=lease_id,
                runtime_id=runtime_id,
                generation=1,
                nonce=None,
                source="print(1)",
            )
        actions = await manager.reconcile()
        assert name not in actions.destroy_orphans
        remaining = _run_docker(["inspect", name], timeout=30)
        assert remaining.returncode != 0
    finally:
        _remove_container(name)
        await engine.dispose()


@pytest.mark.asyncio
async def test_reset_claim_execute_uses_new_environment_generation() -> None:
    """Regression: reset must fence old tickets without bricking the next claim."""
    from types import SimpleNamespace

    from sqlalchemy import select

    from server.infrastructure.mysql import DatabaseConfig, create_engine, create_session_factory
    from server.infrastructure.mysql.models import (
        SandboxEnvironmentModel,
        SandboxLeaseModel,
        SandboxRuntimeInstanceModel,
        SessionModel,
        WorkspaceMemberModel,
    )
    from server.sandbox.contracts import SandboxScope
    from server.sandbox.manager import WarmPoolManager
    from server.sandbox.warm_pool import RuntimeState
    from server.user.schemas import UserCreate
    from server.user.service import UserService

    class FakeDocker:
        config = SimpleNamespace(image="nova-test@sha256:" + "0" * 64)

        async def destroy(self, external_id: str) -> None:
            assert external_id == "runtime-old"

        async def kernel_ready(self, external_id: str) -> bool:
            return external_id == "runtime-new"

        async def execute(self, external_id: str, *, source: str) -> dict[str, object]:
            assert external_id == "runtime-new"
            assert source == "print(1)"
            return {"status": "completed", "stdout": "1\n", "stderr": ""}

        async def managed_runtime_ids(self) -> set[str]:
            return {"runtime-new"}

        async def image_cached(self) -> bool:
            return True

    engine = create_engine(DatabaseConfig(os.environ["NLP_AGENT_DATABASE_URL"], pool_size=2, max_overflow=0))
    factory = create_session_factory(engine)
    now = datetime.now(UTC).replace(tzinfo=None)
    try:
        async with factory.begin() as session:
            user = await UserService(session).create_user(
                UserCreate(username=f"reset{uuid4().hex[:10]}", display_name="Reset", password="InitialPw0rd1")
            )
            workspace_id = await session.scalar(
                select(WorkspaceMemberModel.workspace_id).where(WorkspaceMemberModel.user_id == user.id)
            )
            session_id = str(uuid4())
            environment_id = str(uuid4())
            old_runtime_id = str(uuid4())
            new_runtime_id = str(uuid4())
            lease_id = str(uuid4())
            session.add(
                SessionModel(
                    id=session_id,
                    user_id=user.id,
                    workspace_id=workspace_id,
                    token_hash=f"token-{session_id}",
                    csrf_hash=f"csrf-{session_id}",
                    authorization_version=1,
                    expires_at=now + timedelta(hours=1),
                )
            )
            session.add(
                SandboxEnvironmentModel(
                    id=environment_id,
                    owner_user_id=user.id,
                    workspace_id=workspace_id,
                    generation=1,
                    active_runtime_id=old_runtime_id,
                )
            )
            session.add(
                SandboxRuntimeInstanceModel(
                    id=old_runtime_id,
                    environment_id=environment_id,
                    external_runtime_id="runtime-old",
                    runtime_kind="docker",
                    state=RuntimeState.ASSIGNED,
                    generation=1,
                )
            )
            session.add(
                SandboxRuntimeInstanceModel(
                    id=new_runtime_id,
                    external_runtime_id="runtime-new",
                    runtime_kind="docker",
                    state=RuntimeState.READY_UNBOUND,
                    generation=1,
                )
            )
            # Lease/runtime are linked by a database FK but intentionally do
            # not have an ORM relationship.  Flush the runtime rows first so
            # SQLAlchemy cannot batch a lease insert ahead of its target.
            await session.flush()
            session.add(
                SandboxLeaseModel(
                    id=lease_id,
                    environment_id=environment_id,
                    user_id=user.id,
                    auth_session_id=session_id,
                    runtime_instance_id=old_runtime_id,
                    workspace_id=workspace_id,
                    generation=1,
                    state="active",
                    expires_at=now + timedelta(hours=1),
                )
            )
        manager = WarmPoolManager(
            session_factory=factory,
            docker=FakeDocker(),
            resource_profile_id="python-base",
            ready_target=0,
        )
        print("reset integration: seeded database", flush=True)
        scope = SandboxScope(
            owner_user_id=str(user.id),
            auth_session_id=session_id,
            workspace_id=str(workspace_id),
            generation=1,
            lease_expires_at=now + timedelta(hours=1),
        )
        print("reset integration: reset start", flush=True)
        await asyncio.wait_for(
            manager.reset_runtime(
                scope,
                lease_id=lease_id,
                runtime_id=old_runtime_id,
                generation=1,
            ),
            timeout=60,
        )
        print("reset integration: reset complete", flush=True)
        claim = await asyncio.wait_for(manager.claim(scope, lease_id=lease_id), timeout=60)
        assert claim is not None
        assert claim.runtime.generation == 2
        print("reset integration: claim complete", flush=True)
        result = await asyncio.wait_for(
            manager.execute_claimed(
                scope,
                lease_id=lease_id,
                runtime_id=str(claim.runtime.id),
                generation=claim.runtime.generation,
                nonce=claim.nonce,
                source="print(1)",
            ),
            timeout=60,
        )
        assert result["status"] == "completed"
    finally:
        await engine.dispose()


def test_measured_profile_real_http_rpc_runsc_lifecycle(monkeypatch) -> None:
    """Exercise the production Web/RPC/Manager boundary on disposable CI resources."""
    import json
    import time
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import ExitStack

    import httpx

    from tests.api_http.support.auth import login, same_origin_headers
    from tests.api_http.support.database import MySqlProbe
    from tests.api_http.support.environment import ManagedHttpEnvironment, _redact_diagnostics

    if os.environ.get("GITHUB_ACTIONS") != "true":
        pytest.skip("full real-kernel HTTP lifecycle uses a dedicated GitHub runner")
    # The other integration cases use the job's separate CI database. This
    # harness always creates its own database and refuses inherited URLs.
    for key in ("DATABASE_URL", "REDIS_URL", "NLP_AGENT_DATABASE_URL", "NLP_AGENT_REDIS_URL",
                "MYSQL_URL", "API_HTTP_DATABASE_URL", "API_HTTP_REDIS_URL"):
        monkeypatch.delenv(key, raising=False)
    inspected = _run_docker(["image", "inspect", TEST_IMAGE, "--format", "{{.Id}}"], timeout=30)
    assert inspected.returncode == 0, "the CI runtime image must already be built"
    environment = ManagedHttpEnvironment.start(real_sandbox_image=inspected.stdout.strip())
    probe = MySqlProbe(environment.env["NLP_AGENT_DATABASE_URL"])
    try:
        with ExitStack() as clients_stack:
            clients = {}
            for role in ("student", "teacher", "developer", "guest"):
                client = clients_stack.enter_context(httpx.Client(
                    base_url=environment.web_base_url, timeout=90, trust_env=False,
                ))
                user = environment.users[role]
                login(client, origin=environment.web_origin, username=user.username, password=user.password)
                clients[role] = client

            def write(role, route, payload=None, *, method="POST"):
                client = clients[role]
                session = client.get("/api/v1/auth/session")
                assert session.status_code == 200, "an existing session must remain available"
                return client.request(method, route, json=payload, headers=same_origin_headers(
                    environment.web_origin, csrf_token=session.json()["csrf_token"],
                ))

            def claim(role, *, wait=True):
                deadline = time.monotonic() + (60 if wait else 0)
                while True:
                    response = write(role, "/api/v1/sandbox/lease")
                    assert response.status_code == 200, (
                        f"claim HTTP status {response.status_code}: "
                        + _redact_diagnostics(response.text)[:1000]
                    )
                    payload = response.json()
                    if payload["runtime_available"]:
                        return payload["runtime"]
                    if not wait:
                        return payload
                    assert payload["pool_status"] in {"warming", "busy"}, payload
                    assert time.monotonic() < deadline, "the real pool did not replenish"
                    time.sleep(1)

            def execute(role, ticket, source):
                response = write(role, "/api/v1/sandbox/execute", {"ticket": ticket, "source": source})
                assert response.status_code == 200, f"execution HTTP status {response.status_code}"
                payload = response.json()
                assert payload["status"] == "completed", "real kernel execution did not complete"
                return payload

            def eventually(predicate, description):
                deadline = time.monotonic() + 45
                while not predicate():
                    assert time.monotonic() < deadline, description
                    time.sleep(1)

            def external_id(runtime):
                return probe.scalar(
                    "SELECT external_runtime_id FROM nlp_sandbox_runtime_instances WHERE id=:id",
                    id=runtime["id"],
                )

            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = {role: pool.submit(claim, role) for role in ("student", "teacher")}
                runtimes = {role: future.result() for role, future in futures.items()}
                assert runtimes["student"]["id"] != runtimes["teacher"]["id"]
                owned_ids = [external_id(runtime) for runtime in runtimes.values()]
                assert len(set(owned_ids)) == 2
                for owned_id in owned_ids:
                    result = _run_docker(["inspect", owned_id], timeout=30)
                    assert result.returncode == 0
                    container = json.loads(result.stdout)[0]
                    assert container["Image"] == inspected.stdout.strip()
                    assert container["HostConfig"]["Memory"] == 512 * 1024 * 1024
                    assert container["HostConfig"]["NanoCpus"] == 1_000_000_000
                    assert container["HostConfig"]["Runtime"] == "runsc"
                    assert container["HostConfig"]["NetworkMode"] == "none"
                    assert container["HostConfig"]["ReadonlyRootfs"]

                code = (
                    "assert 'owner_marker' not in globals()\n"
                    "owner_marker = {marker!r}\n"
                    "assert sum(range(100000)) == 4999950000\n"
                    "import csv, io\n"
                    "rows=list(csv.DictReader(io.StringIO('n,v\\n'+''.join(f'{{i}},{{i*2}}\\n' for i in range(20000)))))\n"
                    "assert sum(int(row['v']) for row in rows) == 399980000\n"
                    "import torch\n"
                    "torch.set_num_threads(1)\n"
                    "matrix=torch.ones((256,256))\n"
                    "assert float((matrix @ matrix)[0,0]) == 256.0\n"
                    "print('MIXED_PROFILE_OK')\n"
                )
                executions = {role: pool.submit(execute, role, runtime["ticket"], code.format(marker=role))
                              for role, runtime in runtimes.items()}
                # A developer management request goes through the same Web/DB
                # while actual kernels are executing in the separate Manager.
                assert clients["developer"].get("/api/v1/users").status_code == 200
                assert clients["developer"].get("/api/v1/quota/me").status_code == 200
                results = {role: future.result() for role, future in executions.items()}
                for role, result in results.items():
                    assert result["stdout"].strip() == "MIXED_PROFILE_OK"
                    continued = execute(role, result["ticket"], f"assert owner_marker == {role!r}\nprint('STATE_OK')")
                    assert continued["stdout"].strip() == "STATE_OK"
                replay = write("student", "/api/v1/sandbox/execute", {
                    "ticket": runtimes["student"]["ticket"], "source": "print('must not execute')",
                })
                assert replay.status_code == 403, "the first-claim nonce must not be replayable"
                foreign = write("teacher", "/api/v1/sandbox/execute", {
                    "ticket": results["student"]["ticket"], "source": "print('must not execute')",
                })
                assert foreign.status_code == 403, "tickets must remain scoped to the owner/session"

            claim("guest")
            full_pool = claim("developer", wait=False)
            assert full_pool["pool_status"] == "busy"
            assert full_pool["pool_reason"] == "sandbox_pool_runtime_limit"
            assert not full_pool["runtime_available"]
            student_external_id = external_id(runtimes["student"])
            release = write("student", "/api/v1/sandbox/restart", {"ticket": results["student"]["ticket"]})
            assert release.status_code == 200 and release.json()["status"] == "restarted"
            eventually(lambda: probe.scalar(
                "SELECT state FROM nlp_sandbox_runtime_instances WHERE id=:id",
                id=runtimes["student"]["id"],
            ) == "destroyed", "releasing must free the assigned slot without signing out")
            assert _run_docker(["inspect", student_external_id], timeout=30).returncode != 0
            assert clients["student"].get("/api/v1/auth/session").status_code == 200
            replacement = claim("developer")
            assert replacement["id"] != runtimes["student"]["id"]
            fresh = execute("developer", replacement["ticket"], "assert 'owner_marker' not in globals()\nprint('CLEAN_OK')")
            assert fresh["stdout"].strip() == "CLEAN_OK"

            assert write("guest", "/api/v1/auth/session", method="DELETE").status_code == 204
            eventually(lambda: probe.scalar(
                "SELECT COUNT(*) FROM nlp_sandbox_runtime_instances WHERE state='ready_unbound'",
            ) >= 1, "logout must leave room for the adaptive pool to replenish")
            reset = write("developer", "/api/v1/sandbox/restart", {"ticket": fresh["ticket"]})
            assert reset.status_code == 200 and reset.json()["status"] == "restarted"
            new_generation = claim("developer")
            assert new_generation["id"] != replacement["id"]
            assert new_generation["generation"] > replacement["generation"]
            assert write("developer", "/api/v1/sandbox/execute", {
                "ticket": fresh["ticket"], "source": "print('must not execute')",
            }).status_code == 403
            assert execute("developer", new_generation["ticket"], "print('RESET_OK')")["stdout"].strip() == "RESET_OK"
            for role in ("student", "developer", "teacher"):
                assert write(role, "/api/v1/auth/session", method="DELETE").status_code == 204
            eventually(lambda: probe.scalar("SELECT COUNT(*) FROM nlp_sandbox_leases WHERE state='active'") == 0,
                       "all test-owned leases must be released")
            print("REAL_HTTP_RPC_RUNSC_LIFECYCLE_PASSED: mixed code, owner isolation, nonce fencing, "
                  "management availability, full-pool backpressure, release and reassignment, logout refill and reset", flush=True)
    except Exception:
        print(_redact_diagnostics(environment.diagnostics()))
        raise
    finally:
        probe.close()
        environment.close()
