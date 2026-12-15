import asyncio
from base64 import b64decode
from hashlib import sha256
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from server.sandbox.runner_nsjail import JailSlot, NsJailExecutor, _collect, _config
from server.sandbox.runner_supervisor import ExecutionOutcome, RunnerSupervisor


def test_jail_config_requires_isolated_mounts_and_network(tmp_path):
    config = _config(tmp_path / "rootfs", tmp_path / "policy", tmp_path, 12001)
    for setting in ("clone_newnet", "clone_newns", "clone_newuser", "clone_newpid", "clone_newipc", "iface_no_lo"):
        assert f"{setting}: true" in config
    assert 'outside_id: "12001"' in config
    assert "keep_env: false" in config and "keep_caps: false" in config
    assert "seccomp_policy_file:" in config and "disable_no_new_privs: false" in config
    mounts = [line for line in config.splitlines() if line.startswith("mount ")]
    assert len(mounts) == 6
    for line in mounts:
        assert "mandatory: true" in line and "nodev: true" in line
        writable = any(f'dst: "{dst}"' in line for dst in ("/workspace/artifacts", "/tmp", "/dev/shm"))
        assert ("rw: true" in line) == writable


def test_no_fallback_without_provisioned_slots(tmp_path):
    with pytest.raises(RuntimeError, match="dedicated"):
        NsJailExecutor(binary=tmp_path, rootfs=tmp_path, policy=tmp_path, cgroups=tmp_path, slots=())


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux directory descriptors")
def test_collector_rejects_links_special_files_and_excess_bytes(tmp_path):
    output = tmp_path / "output"
    output.mkdir()
    data = output / "data.csv"
    data.write_bytes(b"42")
    assert _collect(output)[0]["sha256"] == sha256(b"42").hexdigest()
    other = output / "other"
    for create in (lambda: other.symlink_to(data), lambda: os.link(data, other), lambda: os.mkfifo(other),
                   lambda: other.write_bytes(bytes(1048576))):
        create()
        with pytest.raises(ValueError):
            _collect(output)
        other.unlink()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["out_of_memory", "timed_out", "runner_error", "exited"])
async def test_supervisor_preserves_jail_outcome(reason):
    async def execute(body, emit, stop):
        return ExecutionOutcome(0 if reason == "exited" else None, [{"path": "result.csv"}], reason, 1234)

    supervisor = RunnerSupervisor({"runner_id": "test"}, execute)
    job = {"events": [], "stop": asyncio.Event()}
    await supervisor.run(job, {})
    assert job["result"]["reason"] == reason
    assert job["result"]["peak_memory_bytes"] == 1234
    assert bool(job["result"]["artifacts"]) == (reason == "exited")


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "linux", reason="requires a Linux subprocess")
async def test_launcher_failure_never_reports_started(tmp_path):
    # Only the gate and /usr/bin/false run here. No jail or student code is launched.
    launcher = SimpleNamespace(binary=Path("/usr/bin/false"))
    group = SimpleNamespace(path=tmp_path, stop=AsyncMock())
    events = []
    result = await NsJailExecutor._run(launcher, tmp_path / "unused", group, events.append, asyncio.Event())
    assert result == (1, "runner_error")
    assert not events
    group.stop.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "linux" or not os.getenv("NOVA_TEST_NSJAIL_DIR"),
                    reason="requires a provisioned Linux jail host")
async def test_linux_nsjail_base_profile():
    root = Path(os.environ["NOVA_TEST_NSJAIL_DIR"])
    handoffs = set(Path("/tmp").glob("nova-handoff-*"))
    executor = NsJailExecutor(
        binary=root / "nsjail", rootfs=root / "rootfs", policy=root / "python.policy",
        cgroups=Path(os.environ["NOVA_TEST_CGROUP_ROOT"]),
        slots=(JailSlot(root / "slot", int(os.environ["NOVA_TEST_NSJAIL_UID"])),),
    )
    events = []

    def emit(kind, data=""):
        events.append((kind, b64decode(data)))

    source = """from pathlib import Path
import os
assert os.getuid() == 1000
for fd in range(3, 128):
    try:
        os.fstat(fd)
    except OSError:
        continue
    raise AssertionError(f'inherited launcher descriptor: {fd}')
value = int(Path('inputs/data.csv').read_text())
Path('artifacts/result.txt').write_text(str(value + 1))
print(value)
"""
    result = await executor(
        {"source": source, "inputs": [dict(path="data.csv", sha256=sha256(b"42").hexdigest(), content_b64="NDI=")]},
        emit, asyncio.Event(),
    )
    assert result.reason == "exited" and result.code == 0
    assert events[0][0] == "started"
    assert b"".join(data for kind, data in events if kind == "stdout") == b"42\n"
    assert b64decode(result.artifacts[0]["content_b64"]) == b"43"
    assert not any((root / "slot").iterdir())
    assert (root / "slot").stat().st_uid == os.getuid()
    assert (root / "slot").stat().st_mode & 0o777 == 0o700
    assert set(Path("/tmp").glob("nova-handoff-*")) == handoffs


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "linux" or not os.getenv("NOVA_TEST_NSJAIL_DIR"),
                    reason="requires a provisioned Linux jail host")
async def test_linux_nsjail_failed_handoff_is_cleaned(monkeypatch):
    root = Path(os.environ["NOVA_TEST_NSJAIL_DIR"])
    slot = JailSlot(root / "slot", int(os.environ["NOVA_TEST_NSJAIL_UID"]))
    executor = NsJailExecutor(
        binary=root / "nsjail", rootfs=root / "rootfs", policy=root / "python.policy",
        cgroups=Path(os.environ["NOVA_TEST_CGROUP_ROOT"]), slots=(slot,),
    )
    before = Path("/proc/self/mountinfo").read_text()
    handoffs = set(Path("/tmp").glob("nova-handoff-*"))
    original = executor._run

    async def missing_target(config, group, emit, stop, **kwargs):
        return await original(config, group, emit, stop, mount_work=Path("/nonexistent-nova-handoff"))

    monkeypatch.setattr(executor, "_run", missing_target)
    events = []
    result = await executor(dict(source="print('must not run')", inputs=[]), events.append, asyncio.Event())
    assert result.reason == "runner_error" and not events
    assert Path("/proc/self/mountinfo").read_text() == before
    assert set(Path("/tmp").glob("nova-handoff-*")) == handoffs
    slot.validate()
    assert executor.available == [slot]


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "linux" or not os.getenv("NOVA_TEST_NSJAIL_DIR"),
                    reason="requires a provisioned Linux jail host")
async def test_linux_nsjail_timeout_oom_and_output_limits():
    root = Path(os.environ["NOVA_TEST_NSJAIL_DIR"])
    executor = NsJailExecutor(
        binary=root / "nsjail", rootfs=root / "rootfs", policy=root / "python.policy",
        cgroups=Path(os.environ["NOVA_TEST_CGROUP_ROOT"]),
        slots=(JailSlot(root / "slot", int(os.environ["NOVA_TEST_NSJAIL_UID"])),),
    )
    for source, expected in (
        ("import time; time.sleep(60)", "timed_out"),
        ("value = bytearray(1024 * 1024 * 1024)", "out_of_memory"),
    ):
        outcome = await executor(dict(source=source, inputs=[]), lambda *args: None, asyncio.Event())
        assert outcome.reason == expected and not outcome.artifacts
        assert executor.available and not any((root / "slot").iterdir())
    supervisor = RunnerSupervisor({"runner_id": "pressure-test"}, executor)
    job = dict(events=[], stop=asyncio.Event())
    await supervisor.run(job, dict(source="print('a' * 1000000)", inputs=[]))
    assert job["result"]["reason"] == "exited"
    assert job["truncated"] and job["events"][-1]["kind"] == "output_truncated"


@pytest.mark.asyncio
@pytest.mark.skipif(
    sys.platform != "linux" or not os.getenv("NOVA_TEST_NSJAIL_UID_SECOND"),
    reason="requires two provisioned Linux jail slots and identities",
)
async def test_linux_nsjail_parallel_files_network_and_cancellation():
    root = Path(os.environ["NOVA_TEST_NSJAIL_DIR"])
    executor = NsJailExecutor(
        binary=root / "nsjail", rootfs=root / "rootfs", policy=root / "python.policy",
        cgroups=Path(os.environ["NOVA_TEST_CGROUP_ROOT"]),
        slots=(JailSlot(root / "slot", int(os.environ["NOVA_TEST_NSJAIL_UID"])),
               JailSlot(root / "slot-b", int(os.environ["NOVA_TEST_NSJAIL_UID_SECOND"]))),
    )
    started = asyncio.Event()
    cancel = asyncio.Event()
    def first_event(kind, data=""):
        if kind == "started":
            started.set()
    first = asyncio.create_task(executor(
        dict(source="from pathlib import Path; import time; Path('artifacts/private').write_text('secret'); time.sleep(60)", inputs=[]),
        first_event, cancel,
    ))
    try:
        await asyncio.wait_for(started.wait(), 5)
        code = """from pathlib import Path
import socket
assert not Path('artifacts/private').exists()
assert not Path('/proc/1').exists()
assert not Path('/opt/nova').exists()
try:
    Path('main.py').write_text('changed')
except OSError:
    pass
else:
    raise AssertionError('source is writable')
try:
    socket.socket()
except PermissionError:
    pass
else:
    raise AssertionError('network socket allowed')
print('independent')
"""
        outcome = await executor(dict(source=code, inputs=[]), lambda *args: None, asyncio.Event())
        assert outcome.reason == "exited" and outcome.code == 0
        cancel.set()
        assert (await asyncio.wait_for(first, 5)).reason == "cancelled"
    finally:
        cancel.set()
        await first
    assert len(executor.available) == 2
    assert all(not any(slot.root.iterdir()) for slot in executor.available)
