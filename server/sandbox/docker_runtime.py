"""Docker Runtime adapter used only by the future Sandbox Manager process.

The adapter intentionally builds a narrow, inspectable Docker CLI command.
The Web API never invokes it and must not receive a Docker socket.
"""

from __future__ import annotations

from dataclasses import dataclass
import asyncio
import codecs
import json
import os
import re
import shutil
import time
from uuid import uuid4

from .contracts import SandboxScratchTimeoutError
from .runtime_profile import DEFAULT_SANDBOX_RUNTIME_LIMITS


DOCKER_COMMAND_TIMEOUT_SECONDS = 15
PROCESS_REAP_TIMEOUT_SECONDS = 2


def docker_memory_mb(value: str) -> int:
    """Round an explicit Docker memory cap up to whole MiB for capacity guards."""
    match = re.fullmatch(r"([1-9][0-9]*)([bBkKmMgG]?)", value)
    if match is None:
        raise ValueError("sandbox memory must be a positive whole byte/k/m/g quantity")
    multiplier = {"": 1, "b": 1, "k": 1024, "m": 1024**2, "g": 1024**3}[match[2].lower()]
    return (int(match[1]) * multiplier + 1024**2 - 1) // 1024**2


def _available_memory_mb() -> float | None:
    """Return Linux host available memory when the platform exposes it.

    ``SC_AVPHYS_PAGES`` reports immediately free pages on Linux, not the
    reclaimable memory represented by ``MemAvailable``.  Using the former
    makes a healthy host with filesystem cache look exhausted and prevents
    every warm-runtime refill.  Prefer the kernel's ``MemAvailable`` metric
    and retain the sysconf path for non-Linux platforms.
    """
    try:
        with open("/proc/meminfo", "r", encoding="ascii") as meminfo:
            for line in meminfo:
                key, separator, raw_value = line.partition(":")
                if separator and key.strip() == "MemAvailable":
                    value_kb = float(raw_value.strip().split()[0])
                    if value_kb > 0:
                        return value_kb / 1024
                    break
    except (OSError, ValueError, IndexError):
        pass
    try:
        available_pages = os.sysconf("SC_AVPHYS_PAGES")
        page_size = os.sysconf("SC_PAGE_SIZE")
    except (AttributeError, OSError, ValueError):
        return None
    if available_pages <= 0 or page_size <= 0:
        return None
    return available_pages * page_size / (1024 * 1024)


async def _kill_and_reap(process: asyncio.subprocess.Process) -> None:
    """Stop a Docker CLI child without waiting forever on inherited pipes."""
    try:
        process.kill()
    except ProcessLookupError:
        return
    try:
        await asyncio.wait_for(process.wait(), timeout=PROCESS_REAP_TIMEOUT_SECONDS)
    except (TimeoutError, ProcessLookupError):
        # The Docker daemon owns the container lifecycle.  A stuck CLI must
        # never hold the Manager event loop hostage; reconciliation can retry.
        pass


async def _communicate(process: asyncio.subprocess.Process) -> tuple[bytes, bytes]:
    try:
        return await asyncio.wait_for(process.communicate(), timeout=DOCKER_COMMAND_TIMEOUT_SECONDS)
    except TimeoutError as error:
        await _kill_and_reap(process)
        raise TimeoutError("Docker sandbox command timed out") from error


async def _wait(process: asyncio.subprocess.Process) -> None:
    try:
        await asyncio.wait_for(process.wait(), timeout=DOCKER_COMMAND_TIMEOUT_SECONDS)
    except TimeoutError as error:
        await _kill_and_reap(process)
        raise TimeoutError("Docker sandbox command timed out") from error


@dataclass(frozen=True)
class DockerRuntimeConfig:
    image: str
    memory: str = f"{DEFAULT_SANDBOX_RUNTIME_LIMITS.memory_mb}m"
    cpus: str = str(DEFAULT_SANDBOX_RUNTIME_LIMITS.cpu_cores)
    pids_limit: int = DEFAULT_SANDBOX_RUNTIME_LIMITS.pids_limit
    workspace_size: str = f"{DEFAULT_SANDBOX_RUNTIME_LIMITS.workspace_mb}m"
    tmp_size: str = f"{DEFAULT_SANDBOX_RUNTIME_LIMITS.tmp_mb}m"
    shm_size: str = f"{DEFAULT_SANDBOX_RUNTIME_LIMITS.shm_mb}m"
    runtime: str = "runsc"
    allow_local_image_id: bool = False
    namespace: str = "local"

    def __post_init__(self) -> None:
        docker_memory_mb(self.memory)
        local_image_id = re.fullmatch(r"sha256:[0-9a-fA-F]{64}", self.image) is not None
        if "@sha256:" not in self.image and not (local_image_id and self.allow_local_image_id):
            raise ValueError("sandbox runtime image must be pinned by immutable digest")
        if self.runtime != "runsc":
            raise ValueError("Phase 3 sandbox runtime must use gVisor runsc")
        if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,62}[a-z0-9]", self.namespace) and not re.fullmatch(r"[a-z0-9]", self.namespace):
            raise ValueError("sandbox namespace must be a lowercase Docker label value")


class DockerRuntimeAdapter:
    """Build hardened, unassigned warm-runtime containers for a single profile."""

    def __init__(self, config: DockerRuntimeConfig) -> None:
        self.config = config
        self.runtime_kind = "docker"

    @property
    def image_digest(self) -> str:
        """Expose immutable image identity without leaking backend config."""
        return self.config.image

    @property
    def memory_limit_mb(self) -> int:
        return docker_memory_mb(self.config.memory)

    def host_resources(self) -> dict[str, float | None]:
        """Expose only coarse host headroom needed by the Manager guard."""
        disk = shutil.disk_usage("/")
        return {
            "available_memory_mb": _available_memory_mb(),
            "disk_free_gb": disk.free / (1024**3),
        }

    def create_command(self, *, name: str, claim_nonce: str, files_mount: str | None = None, files_max_bytes: int | None = None) -> tuple[str, ...]:
        cmd = [
            "docker", "run", "--detach", "--name", name,
            "--runtime", self.config.runtime,
            # Scope the managed marker to this deployment namespace.  A
            # rolling upgrade can leave an older Manager on the same host;
            # its legacy ``managed=true`` filter must not see this runtime.
            "--label", f"nova.sandbox.managed={self.config.namespace}",
            "--label", f"nova.sandbox.namespace={self.config.namespace}",
            "--label", "nova.sandbox.state=ready_unbound",
            "--read-only", "--network", "none", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges=true",
            "--memory", self.config.memory, "--cpus", self.config.cpus,
            "--pids-limit", str(self.config.pids_limit), "--shm-size", self.config.shm_size,
            "--tmpfs", f"/workspace:rw,nosuid,nodev,size={self.config.workspace_size}",
            "--tmpfs", f"/tmp:rw,nosuid,nodev,size={self.config.tmp_size}",
            "--tmpfs", "/run/nova:rw,nosuid,nodev,uid=10001,gid=10001,mode=700,size=16m",
        ]
        if files_mount:
            access = "" if os.getenv("SANDBOX_FILES_BRIDGE_WRITABLE", "false").lower() == "true" else ",readonly"
            cmd.extend(["--mount", f"type=bind,source={files_mount},target=/files{access}"])
            if files_max_bytes is not None:
                if files_max_bytes <= 0:
                    raise ValueError("file size limit must be positive")
                cmd.extend(["--ulimit", f"fsize={files_max_bytes}:{files_max_bytes}"])
        cmd.extend(["--user", "10001:10001"])
        cmd.append(self.config.image)
        return tuple(cmd)

    def create_l1_command(self, *, name: str, files_mount: str | None = None, files_max_bytes: int | None = None) -> tuple[str, ...]:
        command = list(self.create_command(name=name, claim_nonce="",files_mount=files_mount, files_max_bytes=files_max_bytes))
        command[1] = "create"
        command.remove("--detach")
        return  tuple(command)

    async def files_mount_matches(self, external_runtime_id: str, mount_path: str) -> bool:
        process = await asyncio.create_subprocess_exec(
            "docker", "inspect", "--format", "{{json .Mounts}}", external_runtime_id,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await _communicate(process)
        if process.returncode != 0:
            return False
        mounts = json.loads(stdout)
        return any(mount.get("Type") == "bind" and mount.get("Destination") == "/files"
                   and mount.get("Source") == mount_path
                   and mount.get("RW") is (os.getenv("SANDBOX_FILES_BRIDGE_WRITABLE", "false").lower() == "true") for mount in mounts)

    async def image_cached(self) -> bool:
        process = await asyncio.create_subprocess_exec(
            "docker", "image", "inspect", self.config.image,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        await _wait(process)
        return process.returncode == 0

    async def create_l1(self, *, name: str, files_mount: str | None = None, files_max_bytes: int | None = None) -> str:
        process = await asyncio.create_subprocess_exec(
            *self.create_l1_command(name=name, files_mount=files_mount, files_max_bytes=files_max_bytes),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )
        stdout, stderr = await _communicate(process)
        if process.returncode != 0:
            raise RuntimeError(stderr.decode("utf-8", "replace").strip())
        return stdout.decode("utf-8", "replace").strip()

    async def start_l1(self, external_runtime_id: str) -> None:
        process = await asyncio.create_subprocess_exec("docker", "start", external_runtime_id, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        _, stderr = await _communicate(process)
        if process.returncode != 0:
            raise RuntimeError(stderr.decode("utf-8", "replace").strip())

    async def create_ready(self, *, name: str, claim_nonce: str, files_mount: str | None = None, files_max_bytes: int | None = None) -> str:
        del claim_nonce  # persisted only as a DB hash; never put it in Docker metadata.
        process = await asyncio.create_subprocess_exec(
            *self.create_command(name=name, claim_nonce="",files_mount=files_mount, files_max_bytes=files_max_bytes),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await _communicate(process)
        if process.returncode != 0:
            raise RuntimeError(stderr.decode("utf-8", "replace").strip())
        return stdout.decode("utf-8", "replace").strip()

    async def create_classroom_runtime(self, *, name: str) -> str:
        command = list(self.create_command(name=name, claim_nonce=""))
        command[1] = "create"
        command.remove("--detach")
        # Classroom processes have their own recovery ledger. Keep the global
        # managed label for host admission, outside the interactive reconciler.
        command[command.index(f"nova.sandbox.managed={self.config.namespace}")] = (
            f"nova.sandbox.managed=classroom/{self.config.namespace}"
        )
        command.extend(["sleep", "infinity"])
        process = await asyncio.create_subprocess_exec(
            *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await _communicate(process)
        if process.returncode:
            raise RuntimeError(stderr.decode("utf-8", "replace").strip())
        return stdout.decode().strip()

    async def scratch_reservations(self) -> list[tuple[str, int]]:
        process = await asyncio.create_subprocess_exec(
            "docker", "ps", "--all", "--format",
            '{{.Names}} {{.Label "nova.sandbox.scratch-deadline"}}', "--filter",
            f"label=nova.sandbox.managed=scratch/{self.config.namespace}",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await _communicate(process)
        if process.returncode:
            raise RuntimeError(stderr.decode("utf-8", "replace").strip())
        reservations = []
        for line in stdout.decode().splitlines():
            name, _, deadline = line.partition(" ")
            if not name.startswith("nova-scratch-") or not deadline.isdecimal():
                raise RuntimeError("Invalid Scratch reservation metadata")
            reservations.append((name, int(deadline)))
        return reservations

    async def classroom_runtime_count(self) -> int:
        process = await asyncio.create_subprocess_exec(
            "docker", "ps", "--all", "--quiet", "--filter",
            f"label=nova.sandbox.managed=classroom/{self.config.namespace}",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await _communicate(process)
        if process.returncode:
            raise RuntimeError(stderr.decode("utf-8", "replace").strip())
        return len(stdout.splitlines())

    async def classroom_warm_names(self) -> list[str]:
        prefix = f"nova-warm-class-{self.config.namespace}-"
        process = await asyncio.create_subprocess_exec(
            "docker", "ps", "--all", "--format", "{{.Names}}", "--filter",
            f"label=nova.sandbox.managed=classroom/{self.config.namespace}",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await _communicate(process)
        if process.returncode:
            raise RuntimeError(stderr.decode("utf-8", "replace").strip())
        return [name for name in stdout.decode().splitlines() if name.startswith(prefix)]

    async def bind_classroom_runtime(self, clean_name: str, task_name: str) -> None:
        process = await asyncio.create_subprocess_exec(
            "docker", "rename", clean_name, task_name,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await _communicate(process)
        if process.returncode:
            raise RuntimeError(stderr.decode("utf-8", "replace").strip())

    async def remove_classroom_runtime(self, name: str) -> None:
        try:
            await self.destroy(name)
        except RuntimeError as error:
            if "no such container" not in str(error).lower():
                raise

    async def classroom_peak_memory(self, runtime_id: str) -> int | None:
        process = await asyncio.create_subprocess_exec(
            "docker", "exec", runtime_id, "cat", "/sys/fs/cgroup/memory.peak",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await _communicate(process)
        return int(stdout) if not process.returncode and stdout.strip().isdigit() else None

    async def classroom_files(self, runtime_id: str, inputs: list | None = None):
        process = await asyncio.create_subprocess_exec(
            "docker", "exec", "-i", runtime_id, "python", "-I", "/opt/nova-runtime/classroom_files.py",
            "collect" if inputs is None else "prepare", stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(
                json.dumps(inputs).encode() if inputs is not None else b""), timeout=8)
        finally:
            if process.returncode is None:
                await _kill_and_reap(process)
        if process.returncode:
            raise RuntimeError(stderr.decode("utf-8", "replace")[:512])
        return json.loads(stdout) if inputs is None else None

    async def execute_classroom_script(self, runtime_id: str, source: str, on_output, *, on_start,
                                       timeout_seconds: int, output_limit_bytes: int) -> tuple[int, bool]:
        """Feed a complete script via stdin. Docker's exit code is the control channel."""
        process = await asyncio.create_subprocess_exec(
            "docker", "exec", "-i", runtime_id, "python", "-I", "-u", "-X", "utf8",
            "/opt/nova-runtime/classroom_files.py", "run",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        remaining = output_limit_bytes
        truncated = False
        buffered = []
        finished = asyncio.Event()

        async def drain(stream, name: str):
            nonlocal remaining, truncated
            decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            while chunk := await stream.read(8192):
                accepted = chunk[:remaining]
                remaining -= len(accepted)
                truncated |= len(accepted) != len(chunk)
                if message := decoder.decode(accepted):
                    buffered.append((name, message))
            if tail := decoder.decode(b"", final=True):
                buffered.append((name, tail))

        async def flush():
            while True:
                batch = buffered[:]
                buffered.clear()
                for channel in ("stdout", "stderr"):
                    message = "".join(value for stream, value in batch if stream == channel)
                    if message:
                        await on_output(channel, message)
                if finished.is_set() and not buffered:
                    return
                try:
                    await asyncio.wait_for(finished.wait(), timeout=0.1)
                except TimeoutError:
                    pass

        async def read_output():
            try:
                async with asyncio.TaskGroup() as reading:
                    reading.create_task(drain(process.stdout, "stdout"))
                    reading.create_task(drain(process.stderr, "stderr"))
            finally:
                finished.set()

        async def feed():
            process.stdin.write(source.encode("utf-8"))
            await process.stdin.drain()
            process.stdin.close()

        try:
            async with asyncio.timeout(timeout_seconds):
                if await process.stdout.readline() != b"nova-classroom-ready\n":
                    raise RuntimeError("Classroom interpreter did not become ready")
                await on_start()
                async with asyncio.TaskGroup() as streams:
                    streams.create_task(feed())
                    streams.create_task(read_output())
                    streams.create_task(flush())
                return await process.wait(), truncated
        finally:
            if process.returncode is None:
                await _kill_and_reap(process)

    async def destroy(self, external_runtime_id: str) -> None:
        process = await asyncio.create_subprocess_exec(
            "docker", "rm", "--force", external_runtime_id,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await _communicate(process)
        if process.returncode != 0:
            raise RuntimeError(stderr.decode("utf-8", "replace").strip() or "Docker sandbox destroy failed")

    async def healthy(self, external_runtime_id: str) -> bool:
        process = await asyncio.create_subprocess_exec(
            "docker", "inspect", "--format", "{{.State.Running}}", external_runtime_id,
            stdout=asyncio.subprocess.PIPE,
        )
        stdout, _ = await _communicate(process)
        return process.returncode == 0 and stdout.decode().strip().lower() == "true"

    async def usage(self, external_runtime_id: str) -> dict[str, float]:
        """Read current usage percentages without returning allocation details."""
        process = await asyncio.create_subprocess_exec(
            "docker", "stats", "--no-stream", "--format", "{{.CPUPerc}}|{{.MemPerc}}",
            external_runtime_id,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await _communicate(process)
        if process.returncode != 0:
            raise RuntimeError(stderr.decode("utf-8", "replace").strip() or "Docker sandbox usage unavailable")
        try:
            cpu_raw, memory_raw = stdout.decode("utf-8", "replace").strip().split("|", 1)
            cpu_percent = float(cpu_raw.rstrip("%"))
            memory_percent = float(memory_raw.rstrip("%"))
        except (ValueError, UnicodeDecodeError) as error:
            raise RuntimeError("Docker sandbox returned invalid usage percentages") from error
        if cpu_percent < 0 or memory_percent < 0:
            raise RuntimeError("Docker sandbox returned invalid usage percentages")
        return {"cpu_percent": cpu_percent, "memory_percent": memory_percent}

    async def kernel_ready(self, external_runtime_id: str) -> bool:
        """Probe the actual Kernel protocol without exposing a container port."""
        if not await self.healthy(external_runtime_id):
            return False
        process = await asyncio.create_subprocess_exec(
            "docker", "exec", external_runtime_id,
            "python", "/opt/nova-runtime/nova_runtime.py", "health",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await _communicate(process)
        return process.returncode == 0

    @staticmethod
    def execute_command(
        external_runtime_id: str, *, timeout_seconds: int, output_limit_bytes: int
    ) -> tuple[str, ...]:
        return (
            "docker", "exec", "--interactive", external_runtime_id,
            "python", "/opt/nova-runtime/nova_runtime.py", "execute",
            "--timeout-seconds", str(timeout_seconds),
            "--output-limit-bytes", str(output_limit_bytes),
        )

    async def execute(
        self, external_runtime_id: str, *, source: str,
        timeout_seconds: int = DEFAULT_SANDBOX_RUNTIME_LIMITS.timeout_seconds,
        output_limit_bytes: int = DEFAULT_SANDBOX_RUNTIME_LIMITS.output_limit_bytes,
    ) -> dict[str, object]:
        """Send code through stdin, never through argv, labels, or Docker metadata."""
        if not 1 <= timeout_seconds <= 60:
            raise ValueError("timeout_seconds must be between 1 and 60")
        if not 1 <= output_limit_bytes <= 1_000_000:
            raise ValueError("output_limit_bytes must be between 1 and 1000000")
        process = await asyncio.create_subprocess_exec(
            *self.execute_command(
                external_runtime_id, timeout_seconds=timeout_seconds,
                output_limit_bytes=output_limit_bytes,
            ),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        assert process.stdin is not None
        process.stdin.write(json.dumps({"source": source}).encode("utf-8"))
        await process.stdin.drain()
        process.stdin.close()
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout_seconds + 3)
        except TimeoutError as error:
            await _kill_and_reap(process)
            await self.interrupt(external_runtime_id)
            raise TimeoutError("sandbox execution timed out") from error
        if process.returncode != 0:
            raise RuntimeError(stderr.decode("utf-8", "replace").strip())
        try:
            payload = json.loads(stdout.decode("utf-8"))
        except json.JSONDecodeError as error:
            raise RuntimeError("sandbox runtime returned invalid protocol JSON") from error
        if not isinstance(payload, dict):
            raise RuntimeError("sandbox runtime returned an invalid payload")
        return payload

    async def interrupt(self, external_runtime_id: str) -> None:
        process = await asyncio.create_subprocess_exec(
            "docker", "exec", external_runtime_id,
            "python", "/opt/nova-runtime/nova_runtime.py", "interrupt",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await _wait(process)

    async def run_scratch(
        self, *, source: str,
        timeout_seconds: int = DEFAULT_SANDBOX_RUNTIME_LIMITS.timeout_seconds,
        output_limit_bytes: int = DEFAULT_SANDBOX_RUNTIME_LIMITS.output_limit_bytes,
        files_mount: str | None = None,
        reserve=None,
    ) -> dict[str, object]:
        """Run a model experiment in a fresh hardened process, never a user kernel."""
        if not 1 <= timeout_seconds <= 60:
            raise ValueError("timeout_seconds must be between 1 and 60")
        name = f"nova-scratch-{uuid4().hex}"
        command = [
            "docker", "run",
            "--interactive",
            "--rm",
            "--name", name,
            "--runtime", self.config.runtime,
            "--label", f"nova.sandbox.managed={self.config.namespace}",
            "--label", f"nova.sandbox.namespace={self.config.namespace}",
            "--label", "nova.sandbox.state=ready_unbound",
            "--read-only", "--network", "none", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges=true",
            "--memory", self.config.memory, "--cpus", self.config.cpus,
            "--pids-limit", str(self.config.pids_limit), "--shm-size", self.config.shm_size,
            "--tmpfs", f"/workspace:rw,nosuid,nodev,size={self.config.workspace_size}",
            "--tmpfs", f"/tmp:rw,nosuid,nodev,size={self.config.tmp_size}",
            "--tmpfs", "/run/nova:rw,nosuid,nodev,uid=10001,gid=10001,mode=700,size=16m",
        ]
        if files_mount:
            command.extend(["--mount", f"type=bind,source={files_mount},target=/files"])
        command.extend(["--user", "10001:10001", self.config.image])
        command.extend(("python", "/opt/nova-runtime/nova_runtime.py", "scratch", "--timeout-seconds", str(timeout_seconds), "--output-limit-bytes", str(output_limit_bytes)))
        if reserve is not None:
            command[1] = "create"
            command.remove("--rm")
            label = f"nova.sandbox.managed={self.config.namespace}"
            command[command.index(label)] = f"nova.sandbox.managed=scratch/{self.config.namespace}"
            command[command.index("nova.sandbox.state=ready_unbound")] = (
                f"nova.sandbox.scratch-deadline={int(time.time()) + 120}"
            )
            reserved = False
            try:
                async with reserve():
                    reserved = True
                    creator = await asyncio.create_subprocess_exec(
                        *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                    _, error = await _communicate(creator)
                    if creator.returncode:
                        raise RuntimeError(error.decode("utf-8", "replace").strip())
                return await self._execute_scratch_command(
                    ["docker", "start", "-ai", name], name, source, timeout_seconds)
            finally:
                if reserved:
                    await self.remove_classroom_runtime(name)
        return await self._execute_scratch_command(command, name, source, timeout_seconds)

    async def _execute_scratch_command(self, command, name, source, timeout_seconds):
        process = await asyncio.create_subprocess_exec(
            *command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        payload = json.dumps({"source": source}).encode("utf-8")
        try:
            # Let asyncio own the stdin lifecycle.  Manually closing the pipe
            # before communicate() can race the subprocess transport and leave
            # the runtime reading an empty stream (JSON decode failure).
            stdout, stderr = await asyncio.wait_for(
                process.communicate(input=payload), timeout=timeout_seconds + 3
            )
        except (TimeoutError, asyncio.CancelledError) as error:
            await _kill_and_reap(process)
            # Killing the local Docker CLI does not imply the detached daemon
            # stopped the container. Force removal is therefore mandatory on
            # the known, Manager-generated name.
            try:
                cleanup = await asyncio.create_subprocess_exec(
                    "docker", "rm", "--force", name,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                await _communicate(cleanup)
            except Exception:
                # The original timeout remains authoritative; reconciliation
                # will also find any managed container that survived cleanup.
                pass
            if isinstance(error, asyncio.CancelledError):
                raise
            raise SandboxScratchTimeoutError() from error
        if process.returncode != 0:
            raise RuntimeError(stderr.decode("utf-8", "replace").strip())
        return json.loads(stdout.decode("utf-8"))

    async def managed_runtime_ids(self) -> set[str]:
        """List only this deployment's containers; unknown namespaces are untouched."""
        return await self._managed_runtime_ids()

    async def stopped_runtime_ids(self) -> set[str]:
        """Find exited or dead containers without selecting paused or starting ones."""
        return await self._managed_runtime_ids("--filter", "status=exited", "--filter", "status=dead")

    async def _managed_runtime_ids(self, *filters: str) -> set[str]:
        process = await asyncio.create_subprocess_exec(
            "docker", "ps", "--all", "--no-trunc", "--quiet",
            "--filter", f"label=nova.sandbox.managed={self.config.namespace}",
            "--filter", f"label=nova.sandbox.namespace={self.config.namespace}",
            *filters,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await _communicate(process)
        if process.returncode != 0:
            raise RuntimeError(stderr.decode("utf-8", "replace").strip())
        return {line for line in stdout.decode("utf-8", "replace").splitlines() if line}

    async def host_managed_runtime_count(self) -> int:
        """Count all managed namespaces for the shared host budget guard."""
        process = await asyncio.create_subprocess_exec(
            "docker", "ps", "--all", "--no-trunc", "--quiet",
            # ``label=key`` matches both legacy ``managed=true`` containers
            # and namespace-scoped values used by the current Manager.
            "--filter", "label=nova.sandbox.managed",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await _communicate(process)
        if process.returncode != 0:
            raise RuntimeError(stderr.decode("utf-8", "replace").strip())
        return sum(bool(line.strip()) for line in stdout.decode("utf-8", "replace").splitlines())
