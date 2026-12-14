import asyncio
import sqlite3
import sys
from base64 import b64encode
from datetime import UTC, datetime, timedelta

import pytest

from server.sandbox.runner_supervisor import RunnerSupervisor
from server.sandbox.runner_service import open_journal


def request():
    return dict(
        runner_id="runner",
        runner_epoch="boot",
        task_id="task",
        attempt_id="attempt",
        claim_epoch=1,
        profile_version="python-base",
        expires_at=(datetime.now(UTC) + timedelta(seconds=30)).isoformat(),
    )


@pytest.mark.asyncio
async def test_reservations_and_output_are_bounded():
    async def execute(body, emit, stop):
        emit("started")
        emit("stdout", b64encode(b"a" * 64001).decode())
        emit("stderr", "YQ==")
        return 0, []

    supervisor = RunnerSupervisor(
        {"runner_id": "runner", "runner_epoch": "boot"}, execute, slots=1
    )
    body = request()
    status, lease = await supervisor.handle("reserve", body)
    assert status == 200
    assert await supervisor.handle("reserve", body) == (200, lease)
    for conflict in [
        dict(runner_epoch="old"),
        dict(claim_epoch=2),
        dict(attempt_id="other"),
    ]:
        assert (await supervisor.handle("reserve", dict(body, **conflict)))[0] == 409
    command = dict(body, source="fixture", inputs=[], reservation_token=lease["token"])
    assert (await supervisor.handle("start", command))[0] == 204
    assert (await supervisor.handle("start", dict(command, source="another")))[0] == 409
    await supervisor.jobs["attempt"]["task"]
    _, page = await supervisor.handle("events", dict(body, after=1, limit=128))
    assert [e["kind"] for e in page["events"]] == ["stdout", "output_truncated"]
    assert (await supervisor.handle("result", body))[1]["last_event_sequence"] == 3
    for _ in range(2):
        assert await supervisor.handle("acknowledge-result", body) == (204, None)
    assert (await supervisor.handle("result", body))[0] == 404


@pytest.mark.asyncio
async def test_cleanup_failure_quarantines_generation():
    async def execute(body, emit, stop):
        await stop.wait()
        raise OSError("cleanup failed")

    supervisor = RunnerSupervisor({"runner_epoch": "boot"}, execute)
    body = request()
    _, lease = await supervisor.handle("reserve", body)
    command = dict(body, source="fixture", inputs=[], reservation_token=lease["token"])
    await supervisor.handle("start", command)
    await supervisor.handle("cancel", body)
    await asyncio.wait_for(supervisor.jobs["attempt"]["task"], 1)
    assert not (await supervisor.handle("health", body))[1]["ready"]
    assert not (await supervisor.handle("status", body))[1]["cleanup_confirmed"]
    assert (await supervisor.handle("reserve", dict(body, attempt_id="other")))[
        0
    ] == 409


@pytest.mark.asyncio
async def test_result_survives_restart_until_ack(tmp_path):
    calls = []

    async def execute(body, emit, stop):
        calls.append(body["source"])
        emit("started")
        return 0, []

    def reopen():
        return RunnerSupervisor(
            {"runner_epoch": "boot"},
            execute,
            journal=sqlite3.connect(tmp_path / "attempts.db"),
        )

    first = reopen()
    body = request()
    _, lease = await first.handle("reserve", body)
    command = dict(body, source="fixture", inputs=[], reservation_token=lease["token"])
    await first.handle("start", command)
    await first.jobs["attempt"]["task"]
    first.db.close()
    second = reopen()
    assert await second.handle("start", command) == (204, None)
    assert calls == ["fixture"]
    assert (await second.handle("result", body))[1]["exit_code"] == 0
    assert (await second.handle("events", dict(body, after=0, limit=128)))[1]["events"][
        0
    ]["kind"] == "started"
    assert (await second.handle("acknowledge-result", body))[0] == 204
    second.db.close()
    third = reopen()
    assert (await third.handle("result", body))[0] == 404
    assert not third.quarantined
    third.db.close()


@pytest.mark.asyncio
async def test_failed_result_commit_never_confirms_cleanup(monkeypatch):
    async def execute(body, emit, stop):
        return 0, []

    supervisor = RunnerSupervisor({"runner_epoch": "boot"}, execute)
    job = dict(events=[], state="running", stop=asyncio.Event())
    def fail_commit(job):
        raise sqlite3.OperationalError("disk full")
    monkeypatch.setattr(supervisor, "save", fail_commit)
    await supervisor.run(job, {})
    assert supervisor.quarantined and job["state"] == "collecting"
    assert "finished" not in job and "result" not in job


@pytest.mark.asyncio
async def test_cancel_tombstones_are_bounded():
    supervisor = RunnerSupervisor({"runner_epoch": "boot"}, None)
    supervisor.jobs = {str(i): {} for i in range(4096)}
    assert await supervisor.handle("cancel", request()) == (409, None)
    assert len(supervisor.jobs) == 4096


@pytest.mark.asyncio
async def test_shutdown_signals_running_jobs_even_when_reserved_commit_fails(monkeypatch):
    supervisor = RunnerSupervisor({}, None)
    stop = asyncio.Event()
    drained = asyncio.Event()
    async def running():
        await stop.wait()
        drained.set()
    supervisor.jobs = {
        "reserved": dict(state="reserved", events=[]),
        "running": dict(state="running", stop=stop, task=asyncio.create_task(running())),
    }
    def fail_commit(job):
        raise sqlite3.OperationalError("disk full")
    monkeypatch.setattr(supervisor, "save", fail_commit)
    with pytest.raises(ExceptionGroup, match="shutdown journal"):
        await supervisor.close()
    assert drained.is_set() and supervisor.quarantined


@pytest.mark.asyncio
async def test_interrupted_attempt_is_quarantined_after_restart(tmp_path):
    entered = asyncio.Event()
    async def execute(body, emit, stop):
        entered.set()
        await stop.wait()
        return 0, []

    path = tmp_path / "attempts.db"
    first = RunnerSupervisor({"runner_epoch": "boot"}, execute, journal=sqlite3.connect(path))
    request_body = request()
    _, lease = await first.handle("reserve", request_body)
    command = dict(request_body, source="fixture", inputs=[], reservation_token=lease["token"])
    await first.handle("start", command)
    await entered.wait()
    # Read the on-disk running entry as a replacement process would after a crash.
    journal = sqlite3.connect(path)
    second = RunnerSupervisor({"runner_epoch": "boot"}, execute, journal=journal)
    assert second.quarantined
    assert await second.handle("status", request_body) == (200, dict(state="collecting", cleanup_confirmed=False))
    assert (await second.handle("result", request_body))[0] == 404
    assert (await second.handle("reserve", dict(request_body, attempt_id="new")))[0] == 409
    assert "task" not in second.jobs["attempt"]
    journal.close()
    await first.close()
    assert first.jobs["attempt"]["result"]["reason"] == "cancelled"
    first.db.close()


@pytest.mark.skipif(sys.platform != "linux", reason="uses Linux advisory process locks")
def test_journal_rejects_concurrent_processes_and_symlinks(tmp_path):
    tmp_path.chmod(0o700)
    with open_journal(tmp_path):
        with pytest.raises(BlockingIOError):
            with open_journal(tmp_path):
                pass
    (tmp_path / "attempts.db").unlink()
    (tmp_path / "attempts.db").symlink_to(tmp_path / "other")
    with pytest.raises(ValueError):
        with open_journal(tmp_path):
            pass
