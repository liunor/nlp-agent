import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from server.sandbox.runner_pool import ClassroomRunnerPool


def worker(identity, ready):
    return SimpleNamespace(runner_id=identity, accepting_tasks=ready, workspace_id="pilot",
                           profile_version="python-base", on_change=None, wake=Mock())


def test_pool_routes_notifications_and_accepts_when_one_runner_is_ready():
    first, second = worker("one", False), worker("two", True)
    pool = ClassroomRunnerPool([first, second], [])
    assert pool.accepting_tasks
    callback = Mock()
    pool.on_change = callback
    pool.wake("task")
    for item in (first, second):
        assert item.on_change is callback
        item.wake.assert_called_once_with("task")
    second.accepting_tasks = False
    assert not pool.accepting_tasks
    with pytest.raises(ValueError, match="unique"):
        ClassroomRunnerPool([first, first], [])


@pytest.mark.asyncio
async def test_pool_runs_both_workers_and_drains_them_before_clients_close():
    started = [asyncio.Event(), asyncio.Event()]
    stopped = [asyncio.Event(), asyncio.Event()]

    async def run(index):
        started[index].set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped[index].set()

    workers = [worker("one", True), worker("two", True)]
    for index, item in enumerate(workers):
        item.run = lambda index=index: run(index)
    clients = [SimpleNamespace(close=AsyncMock()), SimpleNamespace(close=AsyncMock())]
    pool = ClassroomRunnerPool(workers, clients)
    task = asyncio.create_task(pool.run())
    await asyncio.wait_for(asyncio.gather(*(event.wait() for event in started)), 1)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert all(event.is_set() for event in stopped)
    await pool.close()
    for client in clients:
        client.close.assert_awaited_once()
