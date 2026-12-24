from base64 import b64encode
from datetime import UTC, datetime
from hashlib import sha256
import json

import httpx
import pytest

from server.sandbox.runner_client import MAX_RESPONSE_BYTES, HttpResidentRunner
from server.sandbox.runner_contracts import RunnerAttempt


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["/runners/second", "/runners/second/"])
async def test_runner_control_path_preserves_prefix_and_authentication(prefix):
    async def handle(request):
        assert request.url.path == "/runners/second/v1/runner/health"
        assert request.headers["Authorization"] == "Bearer " + "a" * 32
        return httpx.Response(200, json=dict(runner_id="second", runner_epoch="boot", ready=True))

    runner = HttpResidentRunner("https://runner.example" + prefix, "a" * 32,
                               runner_id="second", runner_epoch="boot", transport=httpx.MockTransport(handle))
    try:
        assert await runner.ready()
        assert not runner.supports_sync
    finally:
        await runner.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("sequence,cleaned,last", [(2, True, 2), (1, False, 1), (1, True, 2)])
async def test_sync_rejects_inconsistent_snapshots(sequence, cleaned, last):
    async def handle(request):
        assert request.url.path == "/runners/second/v1/runner/sync"
        return httpx.Response(200, json={
            "status": {"state": "finished", "cleanup_confirmed": cleaned},
            "events": [{"sequence": sequence, "kind": "started"}],
            "result": {"last_event_sequence": last, "exit_code": 0, "reason": "exited", "artifacts": []},
        })

    runner = HttpResidentRunner("https://runner.example/runners/second", "a" * 32,
                                runner_id="second", runner_epoch="boot", transport=httpx.MockTransport(handle))
    try:
        with pytest.raises(ValueError, match="gap|requires cleanup"):
            await runner.sync(RunnerAttempt("task", "attempt", 1, "second", "boot"), after=0, limit=1)
    finally:
        await runner.close()


@pytest.mark.asyncio
async def test_resident_runner_https_contract():
    token = "a" * 32
    attempt = RunnerAttempt("task", "attempt", 1, "runner", "boot")
    deadline = datetime(2026, 12, 11, tzinfo=UTC)
    output = "课堂".encode()
    seen = []

    async def handle(request):
        assert request.method == "POST"
        assert request.headers["Authorization"] == f"Bearer {token}"
        payload = json.loads(request.content)
        assert (payload["runner_id"], payload["runner_epoch"]) == ("runner", "boot")
        operation = request.url.path.removeprefix("/v1/runner/")
        seen.append(operation)
        if operation == "health":
            return httpx.Response(200, json={"runner_id": "runner", "runner_epoch": "boot", "ready": True})
        assert (payload["task_id"], payload["attempt_id"], payload["claim_epoch"]) == ("task", "attempt", 1)
        if operation in {"reserve", "renew"}:
            assert payload["expires_at"] == deadline.isoformat()
            return httpx.Response(200, json={"token": "reservation", "expires_at": deadline.isoformat()})
        if operation == "start":
            assert payload["source"] == "print(42)"
            assert payload["reservation_token"] == "reservation"
        if operation == "status":
            return httpx.Response(404)
        if operation == "events":
            assert (payload["after"], payload["limit"]) == (0, 1)
            return httpx.Response(200, json={"events": [{
                "sequence": 1, "kind": "stdout", "content_b64": b64encode(output).decode("ascii"),
            }]})
        if operation == "result":
            return httpx.Response(200, json={
                "last_event_sequence": 1, "exit_code": 0, "reason": "exited",
                "artifacts": [{"path": "report.txt", "sha256": sha256(output).hexdigest(),
                               "content_b64": b64encode(output).decode("ascii")}],
            })
        return httpx.Response(204)

    runner = HttpResidentRunner(
        "https://runner.example", token, runner_id="runner", runner_epoch="boot", transport=httpx.MockTransport(handle)
    )
    try:
        assert await runner.ready()
        reservation = await runner.reserve(attempt, profile_version="python-base", expires_at=deadline)
        await runner.start(reservation, source="print(42)", inputs=())
        assert await runner.status(attempt) is None
        assert (await runner.events(attempt, after=0, limit=1))[0].content == output
        assert (await runner.result(attempt)).artifacts[0].content == output
        assert await runner.renew(reservation, expires_at=deadline) == reservation
        await runner.cancel(attempt)
        await runner.acknowledge_result(attempt)
    finally:
        await runner.close()
    assert seen == ["health", "reserve", "start", "status", "events", "result", "renew", "cancel", "acknowledge-result"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "error", "message"),
    [
        (httpx.Response(302, headers={"Location": "https://other.example"}), httpx.HTTPStatusError, "302"),
        (httpx.Response(200, content=b"x" * (MAX_RESPONSE_BYTES + 1)), ValueError, "permitted size"),
        (httpx.Response(200, json={"runner_id": "runner", "runner_epoch": "stale", "ready": True}),
         ValueError, "configured generation"),
    ],
)
async def test_resident_runner_rejects_invalid_health_response(response, error, message):
    runner = HttpResidentRunner(
        "https://runner.example", "a" * 32, runner_id="runner", runner_epoch="boot",
        transport=httpx.MockTransport(lambda _request: response),
    )
    try:
        with pytest.raises(error, match=message):
            await runner.ready()
    finally:
        await runner.close()
