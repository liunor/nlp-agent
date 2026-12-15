"""Deterministic HTTP Runner for local tests. Submitted source is never executed."""

from base64 import b64encode
from dataclasses import dataclass
import json
from uuid import uuid4

import httpx

from server.sandbox.runner_contracts import RunnerAttempt, RunnerEvent, RunnerResult


@dataclass
class _Attempt:
    token: str = ""
    expires_at: str = ""
    state: str = "reserved"
    source: str | None = None
    acknowledged: bool = False


class FakeClassroomRunner:
    def __init__(self, token: str, *, runner_id: str, runner_epoch: str):
        self.token = token
        self.runner_id = runner_id
        self.runner_epoch = runner_epoch
        self.attempts: dict[RunnerAttempt, _Attempt] = {}
        self.scenarios: dict[str, tuple[tuple[RunnerEvent, ...], RunnerResult]] = {}
        self.starts: list[str] = []
        self.acknowledged: list[RunnerAttempt] = []
        self.finished = False
        self.ready = True
        self.drop_start_response = False
        self.drop_ack_response = False

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.headers.get("Authorization") != f"Bearer {self.token}":
            return httpx.Response(401)
        body = json.loads(request.content)
        if (body["runner_id"], body["runner_epoch"]) != (self.runner_id, self.runner_epoch):
            return httpx.Response(409)
        operation = request.url.path.removeprefix("/v1/runner/")
        if operation == "health":
            return httpx.Response(200, json={
                "runner_id": self.runner_id, "runner_epoch": self.runner_epoch, "ready": self.ready,
            })

        attempt = RunnerAttempt(body["task_id"], body["attempt_id"], body["claim_epoch"], self.runner_id, self.runner_epoch)
        current = self.attempts.get(attempt)
        if operation == "cancel":
            if current is None:
                self.attempts[attempt] = _Attempt(state="cancelled")
            elif current.state != "finished":
                current.state = "cancelled"
            return httpx.Response(204)
        if operation == "reserve" and current is None:
            current = self.attempts[attempt] = _Attempt(token=uuid4().hex, expires_at=body["expires_at"])
        if current is None:
            return httpx.Response(404)
        if operation == "reserve":
            if not current.token or current.state == "cancelled":
                return httpx.Response(409)
            return httpx.Response(200, json={"token": current.token, "expires_at": current.expires_at})
        if operation == "renew":
            if body["reservation_token"] != current.token or current.state not in {"reserved", "running"}:
                return httpx.Response(409)
            current.expires_at = body["expires_at"]
            return httpx.Response(200, json={"token": current.token, "expires_at": current.expires_at})
        if operation == "start":
            if body["reservation_token"] != current.token or current.state == "cancelled":
                return httpx.Response(409)
            self.last_inputs = body["inputs"]
            source = body["source"]
            if source not in self.scenarios:
                return httpx.Response(422)
            if current.source is not None:
                return httpx.Response(204 if current.source == source else 409)
            current.source = source
            current.state = "running"
            self.starts.append(source)
            if self.drop_start_response:
                self.drop_start_response = False
                raise httpx.ReadTimeout("Simulated lost start response", request=request)
            return httpx.Response(204)

        events, result = self.scenarios[current.source] if current.source else ((), None)
        if current.state == "running" and self.finished:
            current.state = "finished"
        if current.state == "cancelled":
            events = events[:2]
            result = RunnerResult(len(events), None, "cancelled", ())
        if operation == "status":
            return httpx.Response(200, json={
                "state": current.state, "cleanup_confirmed": current.state in {"finished", "cancelled"},
            })
        if operation == "events":
            available = events[:2] if current.state == "running" else events
            page = [event for event in available if event.sequence > body["after"]][:body["limit"]]
            return httpx.Response(200, json={"events": [
                {"sequence": event.sequence, "kind": event.kind, "content_b64": _encode(event.content)}
                for event in page
            ]})
        if operation == "result":
            if result is None or current.state not in {"finished", "cancelled"}:
                return httpx.Response(404)
            return httpx.Response(200, json={
                "last_event_sequence": result.last_event_sequence, "exit_code": result.exit_code,
                "reason": result.reason, "peak_memory_bytes": result.peak_memory_bytes,
                "artifacts": [
                    {"path": file.path, "sha256": file.sha256, "content_b64": _encode(file.content)}
                    for file in result.artifacts
                ],
            })
        if operation == "acknowledge-result":
            if current.state not in {"finished", "cancelled"}:
                return httpx.Response(409)
            if not current.acknowledged:
                current.acknowledged = True
                self.acknowledged.append(attempt)
            if self.drop_ack_response:
                self.drop_ack_response = False
                raise httpx.ReadTimeout("Simulated lost acknowledgement response", request=request)
            return httpx.Response(204)
        return httpx.Response(404)


def _encode(data: bytes) -> str:
    return b64encode(data).decode("ascii")
