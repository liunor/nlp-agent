"""Linux-only base-profile adapter. No fallback interpreter or public listener."""

import asyncio
from base64 import b64encode
from contextlib import suppress
from dataclasses import dataclass
from hashlib import sha256
import json
import logging
from time import perf_counter
import os
from pathlib import Path
import stat
import sys
from tempfile import TemporaryDirectory

from .runner_cgroup import task_cgroup
from .runner_contracts import decode_inputs
from .runner_supervisor import ExecutionOutcome


@dataclass(frozen=True)
class JailSlot:
    """One operator-provisioned private tmpfs and host identity per concurrent job."""

    root: Path
    uid: int

    def validate(self):
        if self.uid < 10000 or self.uid == os.getuid() or self.root.resolve(strict=True) != self.root:
            raise ValueError("Expected a dedicated task identity and absolute slot path")
        info = self.root.stat()
        if info.st_uid != os.getuid() or info.st_mode & 0o077 or any(self.root.iterdir()):
            raise RuntimeError("Slot must be private, empty and owned by the launcher")
        mounts = Path("/proc/self/mountinfo").read_text().splitlines()
        if not any(row.split()[4] == str(self.root) and " - tmpfs " in row for row in mounts):
            raise RuntimeError("A separate tmpfs is required for each slot")
        fs = os.statvfs(self.root)
        if not 0 < fs.f_blocks * fs.f_frsize <= 64 << 20 or not 0 < fs.f_files <= 4096:
            raise RuntimeError("Unbounded slot size or inode count")


def _config(rootfs: Path, policy: Path, work: Path, uid: int, mount_work: Path | None = None) -> str:
    lines = [
        'mode: ONCE', 'cwd: "/workspace"', 'time_limit: 16', 'rlimit_cpu: 15',
        'rlimit_core: 0', 'rlimit_fsize: 1', 'rlimit_nofile: 64',
        'keep_env: false', 'keep_caps: false', 'disable_no_new_privs: false',
        'clone_newnet: true', 'iface_no_lo: true', 'clone_newuser: true',
        'clone_newns: true', 'clone_newpid: true', 'clone_newipc: true',
        'clone_newuts: true', 'clone_newcgroup: true', 'mount_proc: false',
        'log_level: ERROR', f'log_file: {json.dumps(str(work / "launcher.log"))}',
        f'seccomp_policy_file: {json.dumps(str(policy))}',
        f'uidmap {{ inside_id: "1000" outside_id: "{uid}" }}',
        f'gidmap {{ inside_id: "1000" outside_id: "{uid}" }}',
        'envar: "HOME=/tmp"', 'envar: "LANG=C.UTF-8"', 'envar: "OMP_NUM_THREADS=1"',
        'envar: "OPENBLAS_NUM_THREADS=1"',
    ]
    for src, dst, writable in (
        (rootfs, "/", False),
        (work / "main.py", "/workspace/main.py", False),
        (work / "inputs", "/workspace/inputs", False),
        (work / "artifacts", "/workspace/artifacts", True),
        (work / "tmp", "/tmp", True),
        (work / "shm", "/dev/shm", True),
    ):
        if mount_work is not None and src.parent == work:
            src = mount_work / src.name
        lines.append(
            f'mount {{ src: {json.dumps(str(src))} dst: "{dst}" is_bind: true mandatory: true '
            f'rw: {str(writable).lower()} nosuid: true nodev: true noexec: {str(dst != "/").lower()} }}'
        )
    return "\n".join(lines) + "\n"


def _collect(directory: Path) -> list[dict]:
    """Read flat regular files only, after cgroup drain, without following links."""
    files = []
    remaining = 1 << 20
    parent = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    try:
        with os.scandir(parent) as entries:
            for entry in entries:
                name = entry.name
                if len(files) >= 16 or len(name) > 240 or not name.isprintable() or ":" in name or "\\" in name:
                    raise ValueError("Invalid artifact manifest")
                if not entry.is_file(follow_symlinks=False):
                    raise ValueError("Only regular artifacts are allowed")
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
                with os.fdopen(fd, "rb") as stream:
                    info = os.fstat(fd)
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > remaining:
                        raise ValueError("Invalid artifact type or size")
                    data = stream.read(remaining + 1)
                    if len(data) != info.st_size:
                        raise ValueError("Artifact changed during collection")
                remaining -= len(data)
                files.append(dict(path=name, sha256=sha256(data).hexdigest(), content_b64=b64encode(data).decode()))
    finally:
        os.close(parent)
    return files


# This trusted helper blocks until the supervisor has placed it in the task cgroup.
_GATE = """import ctypes, json, os, sys
if os.read(0, 1) != b'1':
    sys.exit(125)
handoff = json.loads(sys.argv[1])
if handoff is not None:
    libc = ctypes.CDLL(None, use_errno=True)
    def checked(result):
        if result != 0:
            raise OSError(ctypes.get_errno(), 'Private mount handoff failed')
    checked(libc.unshare(0x00020000))  # CLONE_NEWNS
    checked(libc.mount(None, b'/', None, (1 << 14) | (1 << 18), None))  # REC | PRIVATE
    checked(libc.mount(os.fsencode(handoff[0]), os.fsencode(handoff[1]), None, 4096, None))  # BIND
os.execv(sys.argv[2], sys.argv[2:])
"""

# The trusted interpreter emits the first byte before opening the student's file.
_BOOT = """import os, runpy, sys
sys.argv = ['/workspace/main.py']
os.write(1, b'1')
runpy.run_path(sys.argv[0], run_name='__main__')
"""


class NsJailExecutor:
    def __init__(self, *, binary: Path, rootfs: Path, policy: Path, cgroups: Path, slots: tuple[JailSlot, ...]):
        if sys.platform != "linux" or not slots:
            raise RuntimeError("Linux and dedicated execution slots required")
        if len({s.uid for s in slots}) != len(slots) or len({s.root for s in slots}) != len(slots):
            raise ValueError("Jail slots must not share identities or storage")
        for path in (binary, rootfs, policy):
            if path.resolve(strict=True) != path or path.stat().st_uid != 0 or path.stat().st_mode & 0o022:
                raise ValueError("Expected a trusted root-owned launcher, rootfs and policy")
        if rootfs == Path("/") or not binary.is_file() or not os.access(binary, os.X_OK):
            raise ValueError("Invalid jail root or executable")
        if not os.statvfs(rootfs).f_flag & os.ST_RDONLY:
            raise ValueError("A read-only runtime filesystem is required")
        for path in (binary, policy, cgroups, *(slot.root for slot in slots)):
            if path.resolve(strict=True).is_relative_to(rootfs):
                raise ValueError("Control files and task slots must be outside the runtime")
        if not policy.is_file() or not policy.read_text().strip():
            raise ValueError("Missing seccomp policy")
        for relative in ("workspace/main.py", "workspace/inputs", "workspace/artifacts", "tmp", "dev/shm"):
            target = rootfs / relative
            if target.resolve(strict=True) != target:
                raise ValueError("Unsafe mount destination")
        self.binary, self.rootfs, self.policy, self.cgroups = binary, rootfs, policy, cgroups
        self.available = list(slots)
        for slot in slots:
            slot.validate()
        if len({slot.root.stat().st_dev for slot in slots}) != len(slots):
            raise ValueError("Each slot must have a separate filesystem")

    async def __call__(self, body, emit, stop):
        if not self.available:
            raise RuntimeError("No isolated slot available")
        timings = {"received": perf_counter()}
        slot = self.available.pop()
        slot.validate()
        with TemporaryDirectory(dir=slot.root) as directory, TemporaryDirectory(dir="/tmp", prefix="nova-handoff-") as handoff:
            mount_work = Path(handoff)
            work = Path(directory)
            source = body["source"]
            if not isinstance(source, str) or not 0 < len(source) <= 20000:
                raise ValueError("Invalid source")
            (work / "main.py").write_text(source, encoding="utf-8")
            (work / "main.py").chmod(0o444)
            inputs = work / "inputs"
            inputs.mkdir()
            for item in decode_inputs(body["inputs"]):
                target = inputs / item.path
                target.write_bytes(item.content)
                target.chmod(0o444)
            inputs.chmod(0o555)
            for name in ("artifacts", "tmp", "shm"):
                path = work / name
                path.mkdir(mode=0o700)
                os.chown(path, slot.uid, slot.uid)
            # Only this task can search the handoff after the trusted gate binds it.
            # The outer slot stays launcher-owned 0700 and is never exposed.
            os.chown(work, slot.uid, slot.uid)
            config = work / "jail.cfg"
            config.write_text(_config(self.rootfs, self.policy, work, slot.uid, mount_work))
            async with task_cgroup(self.cgroups, "python-base") as group:
                code, reason = await self._run(config, group, emit, stop, mount_work=mount_work, timings=timings)
                peak, kills = group.usage()
                if kills:
                    reason = "out_of_memory"
                artifacts = []
                if code == 0 and reason == "exited" and not stop.is_set():
                    try:
                        artifacts = _collect(work / "artifacts")
                    except (OSError, ValueError):
                        reason = "runner_error"
        slot.validate()
        self.available.append(slot)
        if "started" in timings and "exited" in timings:
            logging.getLogger(__name__).info(
                "classroom execution task=%s attempt=%s launch_ms=%.2f execution_ms=%.2f cleanup_ms=%.2f",
                body.get("task_id"), body.get("attempt_id"), (timings["started"] - timings["received"]) * 1000,
                (timings["exited"] - timings["started"]) * 1000, (perf_counter() - timings["exited"]) * 1000,
            )
        return ExecutionOutcome(code, artifacts, reason, peak)

    async def _run(self, config, group, emit, stop, *, mount_work=None, timings=None):
        handoff = [str(config.parent), str(mount_work)] if mount_work is not None else None
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-I", "-S", "-c", _GATE, json.dumps(handoff), str(self.binary), "--config", str(config),
            "--", "/usr/bin/python3", "-I", "-B", "-u", "-c", _BOOT,
            env={}, cwd="/", stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        ready = asyncio.Event()

        async def stream(pipe, kind):
            if kind == "stdout":
                if await pipe.read(1) != b"1":
                    return
                if timings is not None:
                    timings["started"] = perf_counter()
                emit("started")
                ready.set()
            else:
                await ready.wait()
            while chunk := await pipe.read(4096):
                emit(kind, b64encode(chunk).decode())

        async def wait_leader():
            # Process.wait() may wait for pipes still held by descendants.
            while proc.returncode is None:
                await asyncio.sleep(0.01)
            if timings is not None:
                timings["exited"] = perf_counter()

        readers = [asyncio.create_task(stream(proc.stdout, "stdout")), asyncio.create_task(stream(proc.stderr, "stderr"))]
        cancelled = asyncio.create_task(stop.wait())
        exited = asyncio.create_task(wait_leader())
        try:
            (group.path / "cgroup.procs").write_text(str(proc.pid))
            if str(proc.pid) not in (group.path / "cgroup.procs").read_text().split():
                raise RuntimeError("Launcher placement was not confirmed")
            if stop.is_set():
                return None, "cancelled"
            proc.stdin.write(b"1")
            await proc.stdin.drain()
            proc.stdin.close()
            done, _ = await asyncio.wait((cancelled, exited), timeout=15, return_when=asyncio.FIRST_COMPLETED)
            if cancelled in done:
                return None, "cancelled"
            if exited not in done:
                return None, "timed_out"
        finally:
            cancelled.cancel()
            proc.stdin.close()
            try:
                await group.stop()
            finally:
                if proc.returncode is None:
                    with suppress(ProcessLookupError):
                        proc.kill()
                async with asyncio.timeout(3):
                    await asyncio.gather(exited, readers[0])
                    if not ready.is_set():
                        readers[1].cancel()
                        await asyncio.gather(readers[1], return_exceptions=True)
                        await proc.stderr.read()
                    else:
                        await readers[1]
                    await proc.wait()
        return proc.returncode, "exited" if ready.is_set() else "runner_error"
