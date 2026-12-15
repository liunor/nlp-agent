"""Trusted Linux fixtures only. Never pass request source to an interpreter."""

import asyncio
from base64 import b64decode, b64encode
from hashlib import sha256
import json
import os
from pathlib import Path
import secrets
import signal
import ssl
import sqlite3
import sys
from tempfile import TemporaryDirectory
from time import monotonic

from server.sandbox.runner_supervisor import RunnerSupervisor

CSV = """import csv
from pathlib import Path
with open("inputs/data.csv") as f:
    result = sum(int(row[0]) for row in csv.reader(f))
print(result)
Path("artifacts/result.txt").write_text(str(result))
"""
WAIT = "import time; print('waiting'); time.sleep(30)"
LIGHT = "print(sum(range(1000)), flush=True)"
FIXTURES = {source: source for source in (CSV, WAIT, LIGHT, "print(42)")}


async def execute(body, emit, stop):
    script = FIXTURES[body["source"]]
    with TemporaryDirectory(dir="/tmp") as temp:
        root = Path(temp)
        (root / "main.py").write_text(script)
        (root / "inputs").mkdir()
        (root / "artifacts").mkdir()
        if script == CSV:
            (file,) = body["inputs"]
            data = b64decode(file["content_b64"], validate=True)
            if (
                file["path"] != "data.csv"
                or len(data) > 1048576
                or sha256(data).hexdigest() != file["sha256"]
            ):
                raise ValueError("Invalid CSV snapshot")
            (root / "inputs/data.csv").write_bytes(data)
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            "-S",
            "-u",
            "main.py",
            cwd=root,
            env={"LANG": "C.UTF-8"},
            start_new_session=True,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        emit("started")

        async def stream(pipe, kind):
            while chunk := await pipe.read(4096):
                emit(kind, b64encode(chunk).decode())

        readers = [
            asyncio.create_task(stream(proc.stdout, "stdout")),
            asyncio.create_task(stream(proc.stderr, "stderr")),
        ]
        cancel = asyncio.create_task(stop.wait())
        wait = asyncio.create_task(proc.wait())
        try:
            await asyncio.wait([cancel, wait], return_when=asyncio.FIRST_COMPLETED)
        finally:
            cancel.cancel()
            if proc.returncode is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            await wait
            await asyncio.gather(*readers)
        files = []
        result = root / "artifacts/result.txt"
        if result.exists():
            data = result.read_bytes()
            files.append(
                dict(
                    path=result.name,
                    sha256=sha256(data).hexdigest(),
                    content_b64=b64encode(data).decode(),
                )
            )
        return proc.returncode, files


async def serve():
    token = "Bearer " + Path("token").read_text()
    runner = RunnerSupervisor(
        dict(runner_id="local-sim", runner_epoch="demo-1"),
        execute,
        journal=sqlite3.connect("/tmp/attempts.db"),
    )

    async def respond(reader):
        headers = (await reader.readuntil(b"\r\n\r\n")).decode("ascii").split("\r\n")
        method, path, _ = headers[0].split()
        fields = dict(
            (k.lower(), v.strip())
            for k, v in (h.split(":", 1) for h in headers[1:] if h)
        )
        if not secrets.compare_digest(fields.get("authorization", ""), token):
            return 401, None
        if method != "POST" or not path.startswith("/v1/runner/"):
            return 404, None
        size = int(fields["content-length"])
        if not 0 < size <= 2000000:
            return 413, None
        body = json.loads(await reader.readexactly(size))
        op = path.removeprefix("/v1/runner/")
        if op == "start" and body["source"] not in FIXTURES:
            return 422, None
        return await runner.handle(op, body)

    async def handler(reader, writer):
        try:
            try:
                code, value = await asyncio.wait_for(respond(reader), 5)
            except (
                ValueError,
                KeyError,
                TypeError,
                TimeoutError,
                asyncio.IncompleteReadError,
            ):
                code, value = 400, None
            data = json.dumps(value).encode() if value is not None else b""
            writer.write(
                f"HTTP/1.1 {code} Response\r\nConnection: close\r\nContent-Length: {len(data)}\r\n\r\n".encode()
                + data
            )
            await writer.drain()
        finally:
            writer.close()

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain("cert.pem", "key.pem")
    server = await asyncio.start_server(handler, "0.0.0.0", 8443, ssl=context)
    async with server:
        await asyncio.gather(server.serve_forever(), runner.sweep())


async def benchmark():
    from math import ceil
    from socket import gethostname

    def resources():
        group = Path("/sys/fs/cgroup")
        return dict(
            fd=len(list(Path("/proc/self/fd").iterdir())),
            dirs=len(list(Path("/tmp").iterdir())),
            pids=int((group / "pids.current").read_text()),
            memory=int((group / "memory.current").read_text()),
            events=(group / "memory.events").read_text().splitlines(),
        )

    baseline = resources()
    print(gethostname(), baseline, flush=True)
    slots = asyncio.Semaphore(2)

    async def one(start):
        async with slots:
            marks = []

            def record(kind, data=""):
                marks.append((kind, round((monotonic() - start) * 1000, 2), data))

            code, files = await execute({"source": LIGHT}, record, asyncio.Event())
            stdout = b"".join(b64decode(data) for kind, _, data in marks if kind == "stdout")
            assert (
                code == 0
                and not files
                and marks[0][0] == "started"
                and stdout == b"499500\n"
            ), f"Fixed fixture failed: exit={code}, events={marks}"
            output_at = next(at for kind, at, _ in marks if kind == "stdout")
            return marks[0][1], output_at, round((monotonic() - start) * 1000, 2)

    for width, repeats in [(2, 1), (8, 1), (40, 1), (40, 25)]:
        rows = []
        for _ in range(repeats):
            start = monotonic()
            rows.extend(await asyncio.gather(*(one(start) for _ in range(width))))
            stats = resources()
            assert stats["dirs"] == baseline["dirs"] and stats["fd"] == baseline["fd"]
            assert "oom_kill 0" in stats["events"]
        print(
            gethostname(),
            len(rows),
            {
                key: [sorted(values)[ceil(q * len(rows)) - 1] for q in (0.5, 0.95)]
                for key, values in zip(
                    ("start", "output", "done"), zip(*rows), strict=True
                )
            },
            stats,
            flush=True,
        )


if __name__ == "__main__":
    asyncio.run(benchmark() if "--benchmark" in sys.argv else serve())
