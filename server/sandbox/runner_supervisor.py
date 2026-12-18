"""Single-generation Runner state machine. Execution requires an injected backend."""

import asyncio
from base64 import b64decode, b64encode
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
import json
import secrets
import sqlite3
from time import time


@dataclass(frozen=True)
class ExecutionOutcome:
    code: int | None
    artifacts: list[dict]
    reason: str
    peak_memory_bytes: int


class RunnerSupervisor:
    """All mutations run on one event loop, including reservation and start."""

    def __init__(self, identity, execute, *, slots=2, retention=300, journal=None):
        self.identity = identity
        self.execute = execute
        self.slots = slots
        self.retention = retention
        self.jobs = {}
        self.quarantined = False
        self.db = journal
        if journal is not None:
            journal.execute(
                "CREATE TABLE IF NOT EXISTS attempts (id TEXT PRIMARY KEY, generation TEXT, data TEXT)"
            )
            for key, generation, payload in journal.execute(
                "SELECT id, generation, data FROM attempts"
            ):
                job = json.loads(payload)
                if json.loads(generation) != identity:
                    if not job.get("ack"):
                        self.quarantined = True
                    continue
                job["owner"] = tuple(job["owner"])
                job["expiry"] = datetime.fromisoformat(job["expiry"])
                job["stop"] = asyncio.Event()
                if job["state"] in {"running", "collecting"}:
                    # Process ownership cannot be reconstructed from a PID after a crash.
                    self.quarantined = True
                    job["state"] = "collecting"
                self.jobs[key] = job

    def save(self, job):
        if self.db is None:
            return
        data = {k: v for k, v in job.items() if k not in {"task", "stop"}}
        data["expiry"] = job["expiry"].isoformat()
        try:
            with self.db:
                self.db.execute(
                    "INSERT OR REPLACE INTO attempts VALUES (?, ?, ?)",
                    (job["id"], json.dumps(self.identity), json.dumps(data)),
                )
        except sqlite3.Error:
            self.quarantined = True
            raise

    def finish(self, job, reason, code=None, artifacts=(), peak=None):
        job.update(
            state="cancelled" if reason == "cancelled" else "finished",
            result=dict(
                last_event_sequence=len(job["events"]),
                exit_code=code,
                reason=reason,
                artifacts=list(artifacts),
                peak_memory_bytes=peak,
            ),
            finished=time(),
        )
        try:
            self.save(job)
        except sqlite3.Error:
            # A result is not safe to acknowledge until its journal commit succeeds.
            job.pop("finished", None)
            job.pop("result", None)
            job["state"] = "collecting"
            raise

    async def run(self, job, body):
        try:

            def emit(kind, content=""):
                events = job["events"]
                if job.get("truncated"):
                    return
                raw = b64decode(content, validate=True)
                remaining = 64000 - job.get("bytes", 0)
                if len(events) >= 1024 or len(raw) > remaining:
                    job["truncated"] = True
                    if remaining and len(events) < 1024:
                        events.append(
                            dict(
                                sequence=len(events) + 1,
                                kind=kind,
                                content_b64=b64encode(raw[:remaining]).decode(),
                            )
                        )
                    kind, content = "output_truncated", ""
                job["bytes"] = job.get("bytes", 0) + len(raw)
                events.append(
                    dict(sequence=len(events) + 1, kind=kind, content_b64=content)
                )

            outcome = await self.execute(body, emit, job["stop"])
            if isinstance(outcome, ExecutionOutcome):
                reason = job.get("reason", outcome.reason)
                self.finish(job, reason, outcome.code, outcome.artifacts if reason == "exited" else [], outcome.peak_memory_bytes)
            else:
                code, artifacts = outcome
                self.finish(job, job.get("reason", "exited"), code, artifacts)
        except Exception:
            # Only a backend that returned normally has confirmed cleanup.
            self.quarantined = True
            job["state"] = "collecting"

    async def sweep(self):
        while True:
            now = datetime.now(UTC)
            for key, job in list(self.jobs.items()):
                if "finished" in job:
                    if time() - job["finished"] > self.retention:
                        if job.get("ack"):
                            if self.db is not None:
                                with self.db:
                                    self.db.execute(
                                        "DELETE FROM attempts WHERE id = ?", (key,)
                                    )
                            del self.jobs[key]
                        else:
                            self.quarantined = True
                elif job["expiry"] <= now:
                    self.stop(job, "timed_out")
            await asyncio.sleep(0.05)

    def stop(self, job, reason):
        if "finished" in job:
            return
        if job["state"] == "reserved":
            self.finish(job, reason)
        else:
            job.setdefault("reason", reason)
            job["stop"].set()

    async def close(self):
        self.quarantined = True
        failures = []
        for job in self.jobs.values():
            try:
                self.stop(job, "cancelled")
            except sqlite3.Error as error:
                # A failed reserved-result commit must not leave other jobs running.
                failures.append(error)
        tasks = [job["task"] for job in self.jobs.values() if "task" in job]
        if tasks:
            async with asyncio.timeout(25):
                await asyncio.gather(*tasks)
        if failures:
            raise ExceptionGroup("Runner shutdown journal failures", failures)

    async def handle(self, op, body):
        if any(body.get(k) != v for k, v in self.identity.items()):
            return 409, None
        if op == "health":
            health = dict(self.identity, ready=not self.quarantined)
            # Old clients reject unknown fields in a health response.
            if body.get("supports_sync") is True:
                health["supports_sync"] = True
            return 200, health
        key = body["attempt_id"]
        owner = (body["task_id"], body["claim_epoch"])
        job = self.jobs.get(key)
        now = datetime.now(UTC)
        if job and job["owner"] != owner:
            return 409, None
        if op in ("reserve", "renew"):
            expiry = datetime.fromisoformat(body["expires_at"])
            if not 0 < (expiry - now).total_seconds() <= 120:
                return 409, None
        if not job and op in ("reserve", "cancel"):
            if len(self.jobs) >= 4096:
                return 409, None
            if op == "reserve" and (
                sum("finished" in j and not j.get("ack") for j in self.jobs.values())
                >= 32
                or self.quarantined
                or body["profile_version"] != "python-base"
                or sum("finished" not in j for j in self.jobs.values()) >= self.slots
            ):
                return 409, None
            job = self.jobs[key] = dict(
                id=key,
                owner=owner,
                events=[],
                state="reserved",
                expiry=expiry if op == "reserve" else now,
                token=secrets.token_hex(32),
                profile_version=body.get("profile_version", "python-base"),
                stop=asyncio.Event(),
            )
            self.save(job)
        if not job:
            if op == "sync":
                return 200, dict(status=None, events=[], result=None)
            return 404, None
        if op == "cancel":
            self.stop(job, "cancelled")
            return 204, None
        if op in {"status", "events", "sync"}:
            status = dict(state=job["state"], cleanup_confirmed="finished" in job)
            if op == "status":
                return 200, status
            after = max(0, body["after"])
            events = job["events"][after : after + min(128, max(0, body["limit"]))]
            if op == "events":
                return 200, dict(events=events)
            # Do not resend artifacts for every page of output.
            result = job.get("result") if status["cleanup_confirmed"] and after + len(events) == len(job["events"]) else None
            return 200, dict(status=status, events=events, result=result)
        if op == "result":
            return (200, job["result"]) if "result" in job else (404, None)
        if op == "acknowledge-result" and "finished" in job:
            job["ack"] = True
            job.pop("result", None)
            job["events"].clear()
            self.save(job)
            return 204, None
        if op in ("start", "renew") and not secrets.compare_digest(
            body["reservation_token"], job["token"]
        ):
            return 409, None
        if op == "start":
            digest = sha256(
                json.dumps([body["source"], body["inputs"]], sort_keys=True).encode()
            ).hexdigest()
            if "digest" in job:
                return (204 if digest == job["digest"] else 409), None
        if "finished" in job or job["expiry"] <= now or job["stop"].is_set():
            return 409, None
        if op in ("reserve", "renew"):
            if op == "reserve" and body["profile_version"] != job.get("profile_version", "python-base"):
                return 409, None
            if op == "renew":
                job["expiry"] = expiry
                self.save(job)
            return 200, dict(token=job["token"], expires_at=job["expiry"].isoformat())
        if op == "start" and not self.quarantined:
            job.update(state="running", digest=digest)
            self.save(job)
            job["task"] = asyncio.create_task(self.run(job, body))
            return 204, None
        return 409, None
