import asyncio
import os
from pathlib import Path
import sys

import pytest

from server.sandbox.runner_cgroup import TaskCgroup, check_delegation, task_cgroup


def test_rejects_ordinary_directory(tmp_path):
    with pytest.raises(ValueError):
        check_delegation(tmp_path)


@pytest.mark.parametrize("profile,cpu,memory,pids", [
    ("python-base", 50000, 256, 32),
    ("python-heavy", 100000, 1024, 64),
])
def test_configure_reads_back_task_limits(tmp_path, profile, cpu, memory, pids):
    for name in ("cpu.max", "memory.max", "memory.swap.max", "memory.oom.group", "pids.max", "cgroup.kill"):
        (tmp_path / name).touch()
    (tmp_path / "memory.peak").write_text("1234")
    (tmp_path / "memory.events").write_text("oom 2\noom_kill 1\n")
    group = TaskCgroup(tmp_path)
    group.configure(profile)
    assert (tmp_path / "cpu.max").read_text() == f"{cpu} 100000"
    assert (tmp_path / "memory.max").read_text() == str(memory * 1024 * 1024)
    assert (tmp_path / "pids.max").read_text() == str(pids)
    assert group.usage() == (1234, 1)
    (tmp_path / "cpu.max").unlink()
    with pytest.raises(FileNotFoundError):
        group.configure(profile)


@pytest.mark.asyncio
async def test_task_cleanup_requires_empty_group(tmp_path):
    events = tmp_path / "cgroup.events"
    events.write_text("populated 1\n")
    group = TaskCgroup(tmp_path)
    cleanup = asyncio.create_task(group.stop())
    await asyncio.sleep(0)
    assert (tmp_path / "cgroup.kill").read_text() == "1"
    assert not cleanup.done()
    events.write_text("populated 0\n")
    await asyncio.wait_for(cleanup, timeout=1)
    events.write_text("frozen 0\n")
    with pytest.raises(KeyError):
        await group.stop()


@pytest.mark.asyncio
@pytest.mark.skipif(
    sys.platform != "linux" or not os.getenv("NOVA_TEST_CGROUP_ROOT"),
    reason="requires a dedicated delegated Linux cgroup v2 subtree",
)
async def test_linux_task_group_kills_only_its_descendants():
    root = Path(os.environ["NOVA_TEST_CGROUP_ROOT"])
    async with task_cgroup(root, "python-base") as first, task_cgroup(root, "python-base") as second:
        processes = []
        try:
            for group in (first, second):
                # Only a trusted fixture runs before placement. Fork after admission.
                proc = await asyncio.create_subprocess_exec(
                    sys.executable, "-I", "-S", "-c",
                    "import os,time; input(); os.fork(); print('ready',flush=True); time.sleep(15)",
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                )
                processes.append(proc)
                (group.path / "cgroup.procs").write_text(str(proc.pid))
                proc.stdin.write(b"start\n")
                await proc.stdin.drain()
                for _ in range(2):
                    assert await asyncio.wait_for(proc.stdout.readline(), 3) == b"ready\n"
            await first.stop()
            await asyncio.wait_for(processes[0].wait(), 3)
            assert processes[1].returncode is None
            assert len((second.path / "cgroup.procs").read_text().split()) == 2
        finally:
            for proc in processes:
                if proc.returncode is None:
                    proc.kill()
            await asyncio.gather(first.stop(), second.stop())
            await asyncio.gather(*(proc.wait() for proc in processes))
    assert not first.path.exists() and not second.path.exists()
