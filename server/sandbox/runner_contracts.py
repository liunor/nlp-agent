"""Internal boundary between classroom scheduling and a resident Runner."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol


@dataclass(frozen=True)
class RunnerAttempt:
    task_id: str
    attempt_id: str
    claim_epoch: int
    runner_id: str
    runner_epoch: str


@dataclass(frozen=True)
class RunnerReservation:
    attempt: RunnerAttempt
    token: str
    expires_at: datetime


@dataclass(frozen=True)
class RunnerFile:
    path: str
    sha256: str
    content: bytes


@dataclass(frozen=True)
class RunnerEvent:
    sequence: int
    kind: Literal["started", "stdout", "stderr", "output_truncated"]
    content: bytes = b""


@dataclass(frozen=True)
class RunnerAttemptStatus:
    state: Literal["reserved", "running", "collecting", "finished", "cancelled", "expired"]
    cleanup_confirmed: bool


@dataclass(frozen=True)
class RunnerResult:
    last_event_sequence: int
    exit_code: int | None
    reason: Literal["exited", "cancelled", "timed_out", "out_of_memory", "runner_error"]
    artifacts: tuple[RunnerFile, ...]
    peak_memory_bytes: int | None = None


class ResidentRunner(Protocol):
    """Receives trusted task requests with the identity of one Runner attempt."""

    async def ready(self) -> bool:
        """Report whether this Runner generation can accept work."""
        ...

    async def reserve(
        self, attempt: RunnerAttempt, *, profile_version: str, expires_at: datetime
    ) -> RunnerReservation:
        """Atomically book capacity and return the same reservation on retry."""
        ...

    async def start(
        self, reservation: RunnerReservation, *, source: str, inputs: tuple[RunnerFile, ...]
    ) -> None:
        """Start the reserved attempt at most once, including after a lost response."""
        ...

    async def status(self, attempt: RunnerAttempt) -> RunnerAttemptStatus | None:
        """Look up the original attempt before deciding how to recover it."""
        ...

    async def renew(self, reservation: RunnerReservation, *, expires_at: datetime) -> RunnerReservation:
        """Extend the current execution lease while the same claim remains valid."""
        ...

    async def cancel(self, attempt: RunnerAttempt) -> None:
        """Prevent this attempt from starting and stop it if already running.

        Cancellation also fences a delayed reserve or start for an attempt the
        Runner has not seen yet. Status confirms when cleanup has completed.
        """
        ...

    async def events(self, attempt: RunnerAttempt, *, after: int, limit: int) -> tuple[RunnerEvent, ...]:
        """Read events strictly after the supplied sequence."""
        ...

    async def result(self, attempt: RunnerAttempt) -> RunnerResult | None:
        """Read a durable result without acknowledging it."""
        ...

    async def acknowledge_result(self, attempt: RunnerAttempt) -> None:
        """Acknowledge a result after its durable commit on the control plane."""
        ...
