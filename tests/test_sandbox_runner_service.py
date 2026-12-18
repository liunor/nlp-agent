import asyncio
from base64 import b64encode
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
import ipaddress
import sqlite3
import ssl

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
import httpx
import pytest

from server.sandbox.runner_client import HttpResidentRunner
from server.sandbox.runner_contracts import RunnerAttempt
from server.sandbox.runner_service import RunnerHTTPService, validate_request
from server.sandbox.runner_supervisor import RunnerSupervisor


IDENTITY = {"runner_id": "runner", "runner_epoch": "boot"}
TOKEN = "a" * 32


def body():
    return dict(IDENTITY, task_id="task", attempt_id="attempt", claim_epoch=1,
                expires_at=(datetime.now(UTC) + timedelta(seconds=30)).isoformat(), profile_version="python-base")


@asynccontextmanager
async def endpoint(tmp_path, execute):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(hours=1))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False)
        .sign(key, hashes.SHA256())
    )
    cert = tmp_path / "certificate.pem"
    cert.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    private = tmp_path / "key.pem"
    private.write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
    ))
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, private)
    journal = sqlite3.connect(tmp_path / "attempts.db")
    supervisor = RunnerSupervisor(IDENTITY, execute, journal=journal)
    service = RunnerHTTPService(supervisor, TOKEN)
    server = await asyncio.start_server(service.handler, "127.0.0.1", 0, ssl=tls, limit=8192)
    context = ssl.create_default_context(cafile=str(cert))
    port = server.sockets[0].getsockname()[1]
    try:
        yield port, context, supervisor
    finally:
        server.close()
        await server.wait_closed()
        connections = list(service.connections)
        for connection in connections:
            connection.cancel()
        await asyncio.gather(*connections, return_exceptions=True)
        await supervisor.close()
        journal.close()


@pytest.mark.asyncio
async def test_runner_reuses_tls_and_authenticates_each_request(tmp_path):
    async with endpoint(tmp_path, None) as (port, context, _):
        async with httpx.AsyncClient(base_url=f"https://127.0.0.1:{port}", verify=context, trust_env=False) as client:
            headers = {"Authorization": f"Bearer {TOKEN}"}
            first = await client.post("/v1/runner/health", headers=headers, json=IDENTITY)
            second = await client.post("/v1/runner/health", headers=headers, json=IDENTITY)
            refused = await client.post("/v1/runner/health", json=IDENTITY)
            assert first.status_code == second.status_code == 200
            assert first.extensions["network_stream"] is second.extensions["network_stream"]
            assert second.extensions["network_stream"] is refused.extensions["network_stream"]
            assert refused.status_code == 401 and refused.headers["connection"] == "close"


@pytest.mark.asyncio
async def test_https_protocol_uses_real_client_and_durable_results(tmp_path):
    calls = []
    async def execute(request, emit, stop):
        calls.append(request["source"])
        emit("started")
        emit("stdout", b64encode("课堂".encode()).decode())
        return 0, []

    async with endpoint(tmp_path, execute) as (port, context, supervisor):
        client = HttpResidentRunner(
            f"https://127.0.0.1:{port}", TOKEN, **IDENTITY,
            transport=httpx.AsyncHTTPTransport(verify=context),
        )
        try:
            assert await client.ready()
            attempt = RunnerAttempt("task", "attempt", 1, **IDENTITY)
            assert client.supports_sync
            assert (await client.sync(attempt, after=0, limit=1)).status is None
            reservation = await client.reserve(
                attempt, profile_version="python-base", expires_at=datetime.now(UTC) + timedelta(seconds=30),
            )
            for _ in range(2):
                await client.start(reservation, source="trusted test fixture", inputs=())
            await supervisor.jobs["attempt"]["task"]
            assert calls == ["trusted test fixture"]
            assert (await client.status(attempt)).cleanup_confirmed
            assert (await client.events(attempt, after=1, limit=128))[0].content == "课堂".encode()
            assert (await client.result(attempt)).exit_code == 0
            first = await client.sync(attempt, after=0, limit=1)
            assert first.status.cleanup_confirmed and first.events[0].sequence == 1
            assert first.result is None
            last = await client.sync(attempt, after=1, limit=1)
            assert last.events == await client.events(attempt, after=1, limit=1)
            assert last.result == await client.result(attempt)
            assert (await client.sync(attempt, after=2, limit=1)).result == last.result
            for _ in range(2):
                await client.acknowledge_result(attempt)
            assert await client.result(attempt) is None
        finally:
            await client.close()


@pytest.mark.asyncio
async def test_https_refuses_bad_auth_identity_and_request_framing(tmp_path):
    async def execute(*args):
        raise AssertionError("Invalid request reached execution")

    async with endpoint(tmp_path, execute) as (port, context, supervisor):
        async with httpx.AsyncClient(base_url=f"https://127.0.0.1:{port}", verify=context, trust_env=False) as client:
            assert (await client.post("/v1/runner/health", json=IDENTITY)).status_code == 401
            headers = {"Authorization": f"Bearer {TOKEN}"}
            assert (await client.post("/v1/runner/health", headers=headers, json=dict(IDENTITY, runner_epoch="old"))).status_code == 409
            invalid = body()
            invalid["expires_at"] = "2026-12-14T00:00:00"
            assert (await client.post("/v1/runner/reserve", headers=headers, json=invalid)).status_code == 400
        for extra in (b"Content-Length: 2\r\n", b"Transfer-Encoding: chunked\r\n", b"Content-Encoding: gzip\r\n"):
            reader, writer = await asyncio.open_connection("127.0.0.1", port, ssl=context)
            writer.write(
                b"POST /v1/runner/health HTTP/1.1\r\nAuthorization: Bearer " + TOKEN.encode()
                + b"\r\nContent-Length: 2\r\n" + extra + b"\r\n{}"
            )
            await writer.drain()
            assert (await reader.readline()).startswith(b"HTTP/1.1 400 ")
            writer.close()
            await writer.wait_closed()
        assert not supervisor.jobs and not supervisor.quarantined


@pytest.mark.parametrize("operation,changes", [
    ("sync", {"after": -1, "limit": 1}),
    ("sync", {"after": 0, "limit": 129}),
    ("events", {"after": -1, "limit": 1}),
    ("events", {"after": 0, "limit": True}),
    ("cancel", {"claim_epoch": True}),
    ("reserve", {"profile_version": "python-heavy"}),
    ("start", {"reservation_token": TOKEN, "source": "x", "inputs": [{"path": "../x", "sha256": "0"*64, "content_b64": ""}]}),
    ("start", {"reservation_token": TOKEN, "source": "x", "inputs": [None]}),
])
def test_invalid_payload_does_not_enter_supervisor(operation, changes):
    with pytest.raises(ValueError):
        validate_request(operation, dict(body(), **changes))


