"""Task-only cgroup v2 control for a trusted Linux launcher."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
import os
from pathlib import Path
from uuid import uuid4

from .runner_contracts import PROFILES


def check_delegation(root: Path) -> None:
    """Require a dedicated, preconfigured subtree. Never modify its parent."""
    mount = Path("/sys/fs/cgroup")
    if not root.is_absolute() or root.resolve(strict=True) != root or mount not in root.parents:
        raise ValueError("Expected a dedicated directory below /sys/fs/cgroup")
    mounts = Path("/proc/self/mountinfo").read_text().splitlines()
    if not any(line.split()[4] == str(mount) and " - cgroup2 " in line for line in mounts):
        raise RuntimeError("cgroup v2 mount required")
    if not os.access(root, os.W_OK):
        raise RuntimeError("Task subtree is not writable")
    enabled = (root / "cgroup.subtree_control").read_text().split()
    if not {"cpu", "memory", "pids"}.issubset(enabled):
        raise RuntimeError("Missing delegated CPU, memory or PID controller")
    if (root / "cgroup.procs").read_text().strip():
        raise RuntimeError("Runner processes must be outside the task subtree")


def _counters(path: Path) -> dict[str, int]:
    return {key: int(value) for key, value in (line.split() for line in path.read_text().splitlines())}


@dataclass(frozen=True)
class TaskCgroup:
    path: Path

    def configure(self, profile: str) -> None:
        cpu, memory, pids = PROFILES[profile]
        limits = {
            "cpu.max": f"{cpu * 100} 100000",
            "memory.max": str(memory * 1024 * 1024),
            "memory.swap.max": "0",
            "memory.oom.group": "1",
            "pids.max": str(pids),
        }
        for name, value in limits.items():
            control = self.path / name
            # Opening an existing control file must never create a substitute.
            with control.open("r+", encoding="ascii") as stream:
                stream.write(value)
            if control.read_text().strip() != value:
                raise RuntimeError(f"Task limit not applied: {name}")
        if not os.access(self.path / "cgroup.kill", os.W_OK):
            raise RuntimeError("Task-wide cleanup is unavailable")
        self.usage()

    def usage(self) -> tuple[int, int]:
        peak = int((self.path / "memory.peak").read_text())
        return peak, _counters(self.path / "memory.events")["oom_kill"]

    async def stop(self) -> None:
        """Drain descendants before artifact collection, even if the leader exited."""
        events = self.path / "cgroup.events"
        if _counters(events)["populated"] == 0:
            return
        (self.path / "cgroup.kill").write_text("1", encoding="ascii")
        async with asyncio.timeout(3):
            while _counters(events)["populated"] != 0:
                await asyncio.sleep(0.02)


@asynccontextmanager
async def task_cgroup(root: Path, profile: str) -> AsyncIterator[TaskCgroup]:
    """The launcher must place the child here before allowing any user code."""
    if profile not in PROFILES:
        raise ValueError("Unknown task profile")
    check_delegation(root)
    group = TaskCgroup(root / f"attempt-{uuid4().hex}")
    group.path.mkdir()
    try:
        group.configure(profile)
        yield group
    finally:
        # Failure propagates to RunnerSupervisor, which withholds cleanup confirmation.
        await group.stop()
        group.path.rmdir()
