import asyncio
import sys
from hashlib import sha256
from tests.load.classroom_local import CSV, WAIT
import ipaddress
import json
import secrets
import shutil
import socket
import ssl
import subprocess
import sysconfig
import tempfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from server.infrastructure.mysql.models import (
    SandboxClassroomQueueModel,
    SandboxClassroomTaskModel,
)
from server.sandbox.classroom_tasks import (
    cancel_classroom_task,
    get_classroom_task,
    submit_classroom_task,
)
from server.sandbox.classroom_worker import ClassroomWorker
from server.sandbox.contracts import SandboxScope
from server.sandbox.runner_client import HttpResidentRunner
from server.sandbox.runner_contracts import RunnerAttempt
from tests.load.classroom_sandbox import WORKLOADS


async def check(root: Path, port: int, local=False):

    transport = httpx.AsyncHTTPTransport(
        verify=ssl.create_default_context(cafile=str(root / "cert.pem"))
    )
    client = HttpResidentRunner(
        f"https://127.0.0.1:{port}",
        (root / "token").read_text(),
        runner_id="local-sim",
        runner_epoch="demo-1",
        transport=transport,
    )
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")

    @event.listens_for(engine.sync_engine, "connect")
    def setup(connection, _):
        connection.run_async(
            lambda driver: driver._execute(
                driver._conn.create_collation,
                "ascii_bin",
                lambda a, b: (a > b) - (a < b),
            )
        )

    factory = async_sessionmaker(engine, expire_on_commit=False)
    published = {}

    async def authorize(db, task):
        return True

    async def publish(db, task, result):
        published[task.id] = result

    worker = ClassroomWorker(
        factory,
        client,
        runner_id="local-sim",
        runner_epoch="demo-1",
        authorize=authorize,
        publish=publish,
    )
    try:
        assert await client.ready()
        if local:
            attempt = RunnerAttempt(
                str(uuid4()), str(uuid4()), 1, "local-sim", "demo-1"
            )
            reservation = await client.reserve(
                attempt,
                profile_version="python-base",
                expires_at=datetime.now(UTC) + timedelta(seconds=2),
            )
            try:
                await client.start(
                    reservation, source="not an approved fixture", inputs=()
                )
            except httpx.HTTPStatusError as error:
                assert error.response.status_code == 422
            else:
                raise AssertionError("Unapproved fixture accepted")
            await client.start(reservation, source=WAIT, inputs=())
            await client.start(reservation, source=WAIT, inputs=())
            async with asyncio.timeout(5):
                while not (result := await client.result(attempt)):
                    await asyncio.sleep(0.1)
            assert (
                result.reason == "timed_out"
                and (await client.status(attempt)).cleanup_confirmed
            )
            assert [
                event.kind for event in await client.events(attempt, after=0, limit=10)
            ] == ["started", "stdout"]
            await client.acknowledge_result(attempt)
            print(
                "Rejected unknown source, deduplicated start, timed out and cleaned up"
            )
        async with engine.begin() as conn:
            await conn.run_sync(SandboxClassroomQueueModel.__table__.create)
            await conn.run_sync(SandboxClassroomTaskModel.__table__.create)
        async with factory.begin() as db:
            db.add(SandboxClassroomQueueModel(id=1))
        batches = (
            [(CSV, WAIT)]
            if local
            else [
                ("print(42)", "print('wait')"),
                (WORKLOADS[1][1], WORKLOADS[2][1]),
            ]
        )
        for scripts in batches:
            tasks = []
            for source in scripts:
                scope = SandboxScope(
                    str(uuid4()),
                    "session",
                    "demo",
                    1,
                    datetime.now(UTC) + timedelta(hours=1),
                )
                async with factory.begin() as db:
                    task = await submit_classroom_task(
                        db,
                        scope,
                        source=source,
                        inputs=[
                            dict(
                                path="data.csv",
                                sha256=sha256(b"20\n22\n").hexdigest(),
                                content_b64="MjAKMjIK",
                            )
                        ]
                        if source == CSV
                        else None,
                        request_key=uuid4().hex,
                        accepting_tasks=True,
                    )
                    tasks.append((scope, task.id))
            await worker.poll()
            await worker.poll()
            if local or scripts[1] == "print('wait')":
                async with factory.begin() as db:
                    await cancel_classroom_task(db, *tasks[1])
            await asyncio.sleep(1)
            await worker.poll()
            async with factory() as db:
                results = [await get_classroom_task(db, *pair) for pair in tasks]
                for task in results:
                    assert task.active_owner_id is None and not task.result_ack_pending
                    print(
                        task.status,
                        task.output["stdout"].strip(),
                        len(published[task.id].artifacts),
                    )
                if local:
                    assert published[results[0].id].artifacts[0].content == b"42"
                if local or scripts[0] == "print(42)":
                    assert [task.status for task in results] == [
                        "completed",
                        "cancelled",
                    ]
                    assert results[0].output["stdout"].strip() == "42"
                else:
                    assert all(task.status == "completed" for task in results)
                    assert (
                        published[results[0].id].artifacts[0].content
                        == b"simulated classroom result"
                    )
    finally:
        await client.close()
        await engine.dispose()


def prepare(root: Path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(hours=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
            ),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    (root / "cert.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (root / "key.pem").write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    (root / "token").write_text(secrets.token_hex(32))
    (root / "workloads.json").write_text(json.dumps(WORKLOADS))
    site = Path(sysconfig.get_path("purelib"))
    for package in ("httpx", "httpcore", "anyio", "idna", "h11", "certifi", "sniffio"):
        if (site / package).is_dir():
            shutil.copytree(
                site / package,
                root / package,
                ignore=shutil.ignore_patterns("__pycache__"),
            )
    shutil.copy(site / "typing_extensions.py", root)
    repo = Path(__file__).resolve().parents[2]
    for path in (
        "tests/load/fake_classroom_runner.py",
        "server/sandbox/runner_contracts.py",
        "server/sandbox/runner_supervisor.py",
        "tests/load/classroom_local.py",
    ):
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(repo / path, root / path)
    shutil.copy(Path(__file__).with_name("classroom_runner_server.py"), root)


def docker(*args):
    return subprocess.check_output(["docker", *args], text=True).strip()


def main():
    if not __debug__:
        raise RuntimeError("Enable assertions for this smoke test")
    with tempfile.TemporaryDirectory() as directory:
        # Keep the private parent on the host and mount only the readable child.
        root = Path(directory) / "sim"
        root.mkdir()
        prepare(root)
        if sysconfig.get_platform().startswith("linux"):
            for path in [root, *root.rglob("*")]:
                path.chmod(0o755 if path.is_dir() else 0o644)
        local = "--local" in sys.argv
        benchmark = "--benchmark" in sys.argv
        container = docker(
            "run",
            *([] if benchmark else ["--rm"]),
            "-d",
            "--read-only",
            "--tmpfs",
            "/tmp:rw,nosuid,nodev,noexec,size=32m,mode=1777",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges=true",
            "--pids-limit",
            "64",
            "--memory",
            "256m",
            "--cpus",
            "1",
            "--user",
            "10001:10001",
            "--mount",
            f"type=bind,source={root},target=/sim,readonly",
            "-w",
            "/sim",
            *(["--network", "none"] if benchmark else ["-p", "127.0.0.1::8443"]),
            "python:3.12-slim",
            "python",
            "-B",
            "-u",
            *(
                ["-m", "tests.load.classroom_local"]
                if local or benchmark
                else ["classroom_runner_server.py"]
            ),
            *(["--benchmark"] if benchmark else []),
        )
        try:
            if benchmark:
                subprocess.run(["docker", "logs", "-f", container], check=True)
                if docker("wait", container) != "0":
                    raise RuntimeError("Benchmark failed")
                return
            port = int(docker("port", container, "8443/tcp").rsplit(":", 1)[1])
            context = ssl.create_default_context(cafile=str(root / "cert.pem"))
            deadline = time.monotonic() + 20
            while True:
                try:
                    with socket.create_connection(
                        ("127.0.0.1", port), timeout=1
                    ) as sock:
                        with context.wrap_socket(sock, server_hostname="127.0.0.1"):
                            break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.2)
            asyncio.run(check(root, port, local))
        finally:
            if benchmark:
                docker("rm", "-f", container)
            else:
                docker("stop", "-t", "1", container)


if __name__ == "__main__":
    main()
