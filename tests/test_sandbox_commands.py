from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


async def test_manager_consumes_requests_while_reconciliation_is_waiting(monkeypatch):
    from server.sandbox import manager_runner as runner

    reconciling = asyncio.Event()
    request_read = asyncio.Event()
    waiting_for_host = asyncio.Event()

    async def reconcile():
        reconciling.set()
        await waiting_for_host.wait()

    async def consume_request(**_kwargs):
        await reconciling.wait()
        request_read.set()
        await waiting_for_host.wait()

    manager = SimpleNamespace(reconcile=reconcile, close=AsyncMock())
    rpc = SimpleNamespace(process_once=consume_request, close=AsyncMock())
    engine = SimpleNamespace(dispose=AsyncMock())
    monkeypatch.setattr(runner.settings, "NLP_AGENT_SANDBOX_DOCKER_IMAGE_DIGEST", "sandbox-image")
    monkeypatch.setattr(runner.settings, "NLP_AGENT_SANDBOX_WARM_POOL_READY_TARGET", 1)
    monkeypatch.setattr(runner.settings, "NLP_AGENT_SANDBOX_ADAPTIVE_POOL_ENABLED", False)
    monkeypatch.setattr(runner.settings, "NLP_AGENT_DATABASE_URL", "mysql+aiomysql://user:password@localhost/fixture")
    monkeypatch.setattr(runner, "create_engine", lambda _config: engine)
    monkeypatch.setattr(runner, "create_session_factory", lambda _engine: None)
    monkeypatch.setattr(runner, "create_runtime_adapter", lambda **_options: None)
    monkeypatch.setattr(runner, "WarmPoolManager", lambda **_options: manager)
    monkeypatch.setattr(runner, "create_sandbox_manager_command_store", lambda: None)
    monkeypatch.setattr(runner, "create_sandbox_manager_rpc_server", lambda _manager: rpc)

    task = asyncio.create_task(runner.run_forever())
    response = asyncio.create_task(request_read.wait())
    try:
        done, _ = await asyncio.wait((task, response), timeout=1, return_when=asyncio.FIRST_COMPLETED)
        if task in done:
            await task
        assert response in done
    finally:
        response.cancel()
        task.cancel()
        await asyncio.gather(response, task, return_exceptions=True)
    rpc.close.assert_awaited_once()
    manager.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_manager_command_store_round_trips_pool_target() -> None:
    from server.sandbox.commands import RedisSandboxManagerCommandStore

    class FakeRedis:
        def __init__(self) -> None:
            self.rows: list[tuple[str, dict[str, str]]] = []
            self.values: dict[str, str] = {}

        async def xadd(self, _stream: str, fields: dict[str, str], **_kwargs: object) -> str:
            identifier = f"0-{len(self.rows) + 1}"
            self.rows.append((identifier, fields))
            return identifier

        async def xread(self, _streams: dict[str, str], **_kwargs: object):
            return [("nova:sandbox:manager:commands", self.rows)]

        async def get(self, key: str):
            return self.values.get(key)

        async def set(self, key: str, value: str, **kwargs: object):
            if kwargs.get("nx") and key in self.values:
                return False
            self.values[key] = value
            return True

    store = RedisSandboxManagerCommandStore(FakeRedis())
    command_id = await store.request_pool_target(
        profile_id="python-base", target=4, reason="class-start"
    )
    cursor, commands = await store.read()
    assert command_id == "0-1"
    assert cursor == "0-1"
    assert commands[0]["target"] == "4"
    assert commands[0]["reason"] == "class-start"
    assert int(commands[0]["target_ttl_seconds"]) > 0
    assert float(commands[0]["expires_at"]) > time.time()
    assert await store.load_cursor() == "0-0"
    await store.save_cursor("0-1")
    assert await store.load_cursor() == "0-1"
    assert await store.is_handled("0-1") is False
    assert await store.mark_handled("0-1") is True
    assert await store.is_handled("0-1") is True
    assert await store.mark_handled("0-1") is False


def test_manager_command_expiry_fails_closed() -> None:
    from server.sandbox.commands import command_expired

    assert command_expired({}) is True
    assert command_expired({"expires_at": "not-a-timestamp"}) is True
    assert command_expired({"expires_at": "1"}, now=2) is True
    assert command_expired({"expires_at": "3"}, now=2) is False


@pytest.mark.asyncio
async def test_pool_target_is_marked_only_after_refill_succeeds() -> None:
    from server.sandbox.manager_runner import process_manager_command

    class CommandStore:
        def __init__(self) -> None:
            self.marked = 0

        async def is_handled(self, _command_id: str) -> bool:
            return False

        async def mark_handled(self, _command_id: str) -> bool:
            self.marked += 1
            return True

    class Manager:
        def __init__(self) -> None:
            self.refills = 0

        async def request_target(self, target: int, *, ttl_seconds: float | None = None) -> None:
            assert target == 4
            assert ttl_seconds == 900

        async def refill(self) -> int:
            self.refills += 1
            if self.refills == 1:
                raise RuntimeError("database unavailable")
            return 1

        def _trace(self, *_args: object, **_kwargs: object) -> None:
            return None

    command = {
        "id": "0-1",
        "type": "pool_target",
        "profile_id": "python-base",
        "target": "4",
        "target_ttl_seconds": "900",
        "expires_at": str(time.time() + 60),
    }
    store = CommandStore()
    manager = Manager()

    assert await process_manager_command(command, command_store=store, manager=manager) is False
    assert store.marked == 0
    assert await process_manager_command(command, command_store=store, manager=manager) is True
    assert store.marked == 1
