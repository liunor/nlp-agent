"""Authenticated, bounded HTTPS transport for the resident Runner contract."""

from __future__ import annotations

from base64 import b64decode, b64encode
from dataclasses import asdict
from datetime import datetime
import re
from typing import Literal
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field

from .runner_contracts import RunnerAttempt, RunnerAttemptStatus, RunnerEvent, RunnerFile, RunnerReservation, RunnerResult, RunnerSnapshot


MAX_RESPONSE_BYTES = 2_000_000
MAX_ARTIFACT_BYTES = 1_048_576


class _Response(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)


class _Health(_Response):
    runner_id: str
    runner_epoch: str
    ready: bool
    supports_sync: bool = False


class _Reservation(_Response):
    token: str = Field(min_length=1, max_length=2048)
    expires_at: datetime


class _Status(_Response):
    state: Literal["reserved", "running", "collecting", "finished", "cancelled", "expired"]
    cleanup_confirmed: bool


class _Event(_Response):
    sequence: int = Field(ge=1)
    kind: Literal["started", "stdout", "stderr", "output_truncated"]
    content_b64: str = ""


class _Events(_Response):
    events: list[_Event] = Field(max_length=128)


class _File(_Response):
    path: str = Field(min_length=1, max_length=240)
    sha256: str = Field(pattern="^[0-9a-f]{64}$")
    content_b64: str


class _Result(_Response):
    last_event_sequence: int = Field(ge=0)
    exit_code: int | None
    reason: Literal["exited", "cancelled", "timed_out", "out_of_memory", "runner_error"]
    artifacts: list[_File] = Field(max_length=16)
    peak_memory_bytes: int | None = Field(default=None, ge=0)


class _Snapshot(_Events):
    status: _Status | None
    result: _Result | None


def validate_runner_connection(origin: str, token: str, runner_id: str, runner_epoch: str) -> None:
    url = urlsplit(origin)
    if (
        url.scheme != "https" or not url.hostname or url.username is not None or url.password is not None
        or (url.path not in {"", "/"} and not re.fullmatch(r"/runners/[A-Za-z0-9_-]{1,64}/?", url.path))
        or url.query or url.fragment
    ):
        raise ValueError("Classroom Runner URL must be a fixed HTTPS origin.")
    if not 32 <= len(token) <= 2048 or not token.isascii() or any(not 33 <= ord(char) <= 126 for char in token):
        raise ValueError("Classroom Runner token must be 32–2048 printable ASCII characters without spaces.")
    if any(not value or len(value) > 128 or not value.isascii() for value in (runner_id, runner_epoch)):
        raise ValueError("Classroom Runner ID and generation are required.")


class HttpResidentRunner:
    def __init__(
        self, origin: str, token: str, *, runner_id: str, runner_epoch: str,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        validate_runner_connection(origin, token, runner_id, runner_epoch)
        self.supports_sync = False
        self.runner_id = runner_id
        self.runner_epoch = runner_epoch
        self._client = httpx.AsyncClient(
            base_url=origin, timeout=5.0, trust_env=False, follow_redirects=False,
            headers={"Authorization": f"Bearer {token}", "Accept-Encoding": "identity"},
            transport=transport,
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def _request(
        self, operation: str, *, attempt: RunnerAttempt | None = None,
        allow_missing: bool = False, has_body: bool = True, **parameters: object,
    ) -> bytes | None:
        identity = {"runner_id": self.runner_id, "runner_epoch": self.runner_epoch}
        if attempt is not None:
            if attempt.runner_id != self.runner_id or attempt.runner_epoch != self.runner_epoch:
                raise ValueError("Attempt belongs to a different Runner generation.")
            identity = asdict(attempt)
        async with self._client.stream("POST", f"v1/runner/{operation}", json={**identity, **parameters}) as response:
            missing = allow_missing and response.status_code == 404
            if not missing:
                response.raise_for_status()
                if not has_body and response.status_code != 204:
                    raise ValueError("Runner command must return HTTP 204.")
            if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                raise ValueError("Runner responses must use identity encoding.")
            body = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=16_384):
                if len(body) + len(chunk) > MAX_RESPONSE_BYTES:
                    raise ValueError("Runner response exceeds the permitted size.")
                body.extend(chunk)
            # Drain even empty 204/404 frames so httpx can return the TLS socket to its pool.
            return bytes(body) if has_body and not missing else None

    async def ready(self) -> bool:
        health = _Health.model_validate_json(await self._request("health", supports_sync=True) or b"")
        if (health.runner_id, health.runner_epoch) != (self.runner_id, self.runner_epoch):
            raise ValueError("Runner health response identity does not match the configured generation.")
        self.supports_sync = health.supports_sync
        return health.ready

    async def reserve(self, attempt: RunnerAttempt, *, profile_version: str, expires_at: datetime) -> RunnerReservation:
        body = await self._request(
            "reserve", attempt=attempt, profile_version=profile_version, expires_at=expires_at.isoformat()
        )
        return self._reservation(attempt, body)

    @staticmethod
    def _reservation(attempt: RunnerAttempt, body: bytes | None) -> RunnerReservation:
        value = _Reservation.model_validate_json(body or b"")
        if value.expires_at.utcoffset() is None:
            raise ValueError("Runner reservation expiration requires an offset.")
        return RunnerReservation(attempt, value.token, value.expires_at)

    async def start(self, reservation: RunnerReservation, *, source: str, inputs: tuple[RunnerFile, ...]) -> None:
        await self._request(
            "start", attempt=reservation.attempt, has_body=False, reservation_token=reservation.token, source=source,
            inputs=[
                {"path": file.path, "sha256": file.sha256, "content_b64": b64encode(file.content).decode("ascii")}
                for file in inputs
            ],
        )

    async def status(self, attempt: RunnerAttempt) -> RunnerAttemptStatus | None:
        body = await self._request("status", attempt=attempt, allow_missing=True)
        if body is None:
            return None
        value = _Status.model_validate_json(body)
        return RunnerAttemptStatus(value.state, value.cleanup_confirmed)

    async def renew(self, reservation: RunnerReservation, *, expires_at: datetime) -> RunnerReservation:
        body = await self._request(
            "renew", attempt=reservation.attempt, reservation_token=reservation.token, expires_at=expires_at.isoformat()
        )
        return self._reservation(reservation.attempt, body)

    async def cancel(self, attempt: RunnerAttempt) -> None:
        await self._request("cancel", attempt=attempt, has_body=False)

    async def events(self, attempt: RunnerAttempt, *, after: int, limit: int) -> tuple[RunnerEvent, ...]:
        body = await self._request("events", attempt=attempt, after=after, limit=limit)
        return self._events(_Events.model_validate_json(body or b"").events, limit)

    @staticmethod
    def _events(values: list[_Event], limit: int) -> tuple[RunnerEvent, ...]:
        if len(values) > limit:
            raise ValueError("Runner returned more events than requested.")
        return tuple(RunnerEvent(event.sequence, event.kind, b64decode(event.content_b64, validate=True)) for event in values)

    async def result(self, attempt: RunnerAttempt) -> RunnerResult | None:
        body = await self._request("result", attempt=attempt, allow_missing=True)
        if body is None:
            return None
        return self._result(_Result.model_validate_json(body))

    @staticmethod
    def _result(value: _Result) -> RunnerResult:
        artifacts = tuple(
            RunnerFile(file.path, file.sha256, b64decode(file.content_b64, validate=True)) for file in value.artifacts
        )
        if sum(len(file.content) for file in artifacts) > MAX_ARTIFACT_BYTES:
            raise ValueError("Runner artifacts exceed the permitted size.")
        return RunnerResult(value.last_event_sequence, value.exit_code, value.reason, artifacts, value.peak_memory_bytes)

    async def sync(self, attempt: RunnerAttempt, *, after: int, limit: int) -> RunnerSnapshot:
        body = await self._request("sync", attempt=attempt, after=after, limit=limit)
        page = _Snapshot.model_validate_json(body or b"")
        if page.status is None:
            if page.events or page.result is not None:
                raise ValueError("Unknown attempt returned data.")
            return RunnerSnapshot(None)
        status = RunnerAttemptStatus(page.status.state, page.status.cleanup_confirmed)
        events = self._events(page.events, limit)
        if any(event.sequence != i for i, event in enumerate(events, after + 1)):
            raise ValueError("Runner snapshot has a gap in the event sequence.")
        result = None
        if page.result is not None:
            if not status.cleanup_confirmed or page.result.last_event_sequence != after + len(events):
                raise ValueError("Runner result requires cleanup and the final event page.")
            result = self._result(page.result)
        return RunnerSnapshot(status, events, result)

    async def acknowledge_result(self, attempt: RunnerAttempt) -> None:
        await self._request("acknowledge-result", attempt=attempt, has_body=False)
