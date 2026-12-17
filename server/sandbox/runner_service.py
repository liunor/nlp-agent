"""Private HTTPS Runner service. Start only on a provisioned Linux execution node."""

import argparse
import asyncio
from contextlib import contextmanager, suppress
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import secrets
import signal
import sqlite3
import ssl

from .runner_cgroup import check_delegation
from .runner_contracts import decode_inputs
from .runner_nsjail import JailSlot, NsJailExecutor
from .runner_supervisor import RunnerSupervisor


logger = logging.getLogger(__name__)
OPERATIONS = {"health", "reserve", "renew", "start", "status", "cancel", "events", "sync", "result", "acknowledge-result"}
MAX_BODY = 2_000_000
MAX_REQUESTS_PER_CONNECTION = 100


def _text(value, maximum=128):
    return isinstance(value, str) and 0 < len(value) <= maximum and value.isascii() and all(
        33 <= ord(char) <= 126 for char in value
    )


def validate_request(operation, body):
    if not isinstance(body, dict) or not all(_text(body.get(key)) for key in ("runner_id", "runner_epoch")):
        raise ValueError("Invalid Runner identity")
    if operation == "health":
        return
    if not all(_text(body.get(key)) for key in ("task_id", "attempt_id")):
        raise ValueError("Invalid attempt identity")
    if type(body.get("claim_epoch")) is not int or not 1 <= body["claim_epoch"] <= 2**63 - 1:
        raise ValueError("Invalid claim epoch")
    if operation in {"reserve", "renew"}:
        if not isinstance(body.get("expires_at"), str):
            raise ValueError("Missing reservation expiry")
        expiry = datetime.fromisoformat(body["expires_at"])
        if expiry.utcoffset() is None:
            raise ValueError("Expiry requires a UTC offset")
    if operation == "reserve" and body.get("profile_version") != "python-base":
        raise ValueError("Unsupported execution profile")
    if operation in {"start", "renew"} and not _text(body.get("reservation_token"), 2048):
        raise ValueError("Invalid reservation token")
    if operation == "start":
        if not isinstance(body.get("source"), str) or not 0 < len(body["source"]) <= 20000:
            raise ValueError("Invalid source")
        inputs = body.get("inputs")
        if not isinstance(inputs, list) or any(
            not isinstance(item, dict) or set(item) != {"path", "sha256", "content_b64"}
            or not all(isinstance(value, str) for value in item.values()) for item in inputs
        ):
            raise ValueError("Invalid input snapshot")
        decode_inputs(inputs)
    if operation in {"events", "sync"}:
        if type(body.get("after")) is not int or body["after"] < 0:
            raise ValueError("Invalid event cursor")
        if type(body.get("limit")) is not int or not 1 <= body["limit"] <= 128:
            raise ValueError("Invalid page size")


class RunnerHTTPService:
    """Bounded sequential HTTP/1.1 requests over TLS. No request data is logged."""

    def __init__(self, supervisor, token):
        if not _text(token, 2048) or len(token) < 32:
            raise ValueError("Runner token must contain at least 32 printable ASCII characters")
        self.supervisor = supervisor
        self.authorization = ("Bearer " + token).encode("ascii")
        self.active = 0
        self.connections = set()

    async def respond(self, reader):
        header = await reader.readuntil(b"\r\n\r\n")
        if len(header) > 8192:
            return 431, None, False
        lines = header[:-4].split(b"\r\n")
        method, path, version = lines[0].split(b" ")
        if version != b"HTTP/1.1":
            return 400, None, False
        fields = {}
        for line in lines[1:]:
            key, value = line.split(b":", 1)
            key = key.lower()
            if key in fields or not key or key.strip() != key:
                return 400, None, False
            fields[key] = value.strip()
        if not secrets.compare_digest(fields.get(b"authorization", b""), self.authorization):
            return 401, None, False
        if b"transfer-encoding" in fields or b"content-encoding" in fields or b"expect" in fields:
            return 400, None, False
        operation = path.decode("ascii").removeprefix("/v1/runner/")
        if method != b"POST" or not path.startswith(b"/v1/runner/") or operation not in OPERATIONS:
            return 404, None, False
        length = fields.get(b"content-length", b"")
        if not length.isdigit() or not 0 < int(length) <= MAX_BODY:
            return 413, None, False
        body = json.loads(await reader.readexactly(int(length)))
        validate_request(operation, body)
        code, value = await self.supervisor.handle(operation, body)
        # A missing attempt is normal before reserve. Only reuse fully read frames.
        keep = fields.get(b"connection", b"").lower() in {b"", b"keep-alive"}
        return code, value, keep and code in {200, 204, 404}

    async def handler(self, reader, writer):
        current = asyncio.current_task()
        self.connections.add(current)
        self.active += 1
        try:
            for index in range(MAX_REQUESTS_PER_CONNECTION):
                async with asyncio.timeout(10):
                    try:
                        code, value, keep = (503, None, False) if self.active > 32 else await self.respond(reader)
                    except (asyncio.IncompleteReadError, ConnectionError):
                        return
                    except (ValueError, KeyError, TypeError, OverflowError, asyncio.LimitOverrunError):
                        code, value, keep = 400, None, False
                    except Exception:
                        self.supervisor.quarantined = True
                        logger.error("Runner request failed, admission closed")
                        code, value, keep = 503, None, False
                    data = json.dumps(value, ensure_ascii=True).encode("ascii") if value is not None else b""
                    if len(data) > MAX_BODY:
                        self.supervisor.quarantined = True
                        code, data, keep = 503, b"", False
                    keep = keep and index + 1 < MAX_REQUESTS_PER_CONNECTION
                    connection = "keep-alive" if keep else "close"
                    length = "" if code == 204 else f"Content-Length: {len(data)}\r\n"
                    writer.write(
                        f"HTTP/1.1 {code} Response\r\nContent-Type: application/json\r\n"
                        f"{length}Connection: {connection}\r\n\r\n".encode("ascii") + data
                    )
                    await writer.drain()
                    if not keep:
                        return
        except (OSError, TimeoutError):
            pass
        finally:
            self.active -= 1
            self.connections.discard(current)
            writer.close()
            with suppress(OSError, TimeoutError):
                async with asyncio.timeout(1):
                    await writer.wait_closed()


@contextmanager
def open_journal(directory: Path):
    """Hold a process lock for the entire service lifetime on the dedicated node."""
    import fcntl

    if directory.resolve(strict=True) != directory:
        raise ValueError("Expected an absolute journal directory")
    info = directory.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Journal directory must be private and owned by the launcher")
    lock = directory / "runner.lock"
    with lock.open("a+b") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = directory / "attempts.db"
        if path.is_symlink():
            raise ValueError("Journal cannot be a symbolic link")
        journal = sqlite3.connect(path)
        path.chmod(0o600)
        try:
            journal.execute("PRAGMA journal_mode=WAL")
            journal.execute("PRAGMA synchronous=FULL")
            yield journal
        finally:
            journal.close()


def load_settings(path):
    settings = json.loads(path.read_text(encoding="utf-8"))
    for key in ("runner_id", "runner_epoch"):
        if not _text(settings.get(key)):
            raise ValueError("Invalid configured Runner identity")
    if type(settings.get("port", 8443)) is not int or not 1 <= settings.get("port", 8443) <= 65535:
        raise ValueError("Invalid TLS port")
    return settings


async def serve(settings):
    os.umask(0o077)
    executor = NsJailExecutor(
        binary=Path(settings["binary"]), rootfs=Path(settings["rootfs"]), policy=Path(settings["policy"]),
        cgroups=Path(settings["cgroups"]),
        slots=tuple(JailSlot(Path(slot["root"]), slot["uid"]) for slot in settings["slots"]),
    )
    check_delegation(executor.cgroups)
    token = Path(settings["token_file"]).read_text(encoding="ascii").rstrip("\r\n")
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.load_cert_chain(settings["certificate"], settings["private_key"])
    with open_journal(Path(settings["journal_dir"])) as journal:
        supervisor = RunnerSupervisor(
            {key: settings[key] for key in ("runner_id", "runner_epoch")}, executor,
            slots=len(settings["slots"]), journal=journal,
        )
        service = RunnerHTTPService(supervisor, token)
        shutdown = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, shutdown.set)
        server = await asyncio.start_server(
            service.handler, settings.get("host", "127.0.0.1"), settings.get("port", 8443),
            ssl=tls, ssl_handshake_timeout=5, ssl_shutdown_timeout=1, limit=8192, backlog=32,
        )
        logger.info("Runner TLS listener started")
        sweeper = asyncio.create_task(supervisor.sweep())
        stopped = asyncio.create_task(shutdown.wait())
        try:
            await asyncio.wait((sweeper, stopped), return_when=asyncio.FIRST_COMPLETED)
            if sweeper.done():
                await sweeper
        finally:
            server.close()
            supervisor.quarantined = True
            connections = list(service.connections)
            for task in (sweeper, stopped, *connections):
                task.cancel()
            await asyncio.gather(sweeper, stopped, *connections, return_exceptions=True)
            await server.wait_closed()
            await supervisor.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    asyncio.run(serve(load_settings(args.config)))


if __name__ == "__main__":
    main()
