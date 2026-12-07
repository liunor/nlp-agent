"""Bound failed and in-flight password checks across web and monitor workers."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import logging
import math
from time import monotonic
from typing import Any
from uuid import uuid4

from redis.exceptions import RedisError

from server.web.auth import LoginRateLimitError

logger = logging.getLogger(__name__)

# Count the request before password verification. Redis runs the check and
# reservation for both limits together, using the Redis clock on every worker.
_RESERVE = """
local time = redis.call('TIME')
local now = tonumber(time[1]) * 1000 + math.floor(tonumber(time[2]) / 1000)
local retry = 0
for i = 1, #KEYS do
    local window = tonumber(ARGV[2 * i])
    redis.call('ZREMRANGEBYSCORE', KEYS[i], '-inf', now - window)
    local count = redis.call('ZCARD', KEYS[i])
    local maximum = tonumber(ARGV[2 * i - 1])
    if count >= maximum then
        local entry = redis.call('ZRANGE', KEYS[i], count - maximum, count - maximum, 'WITHSCORES')
        retry = math.max(retry, math.max(1, math.ceil((tonumber(entry[2]) + window - now) / 1000)))
    end
end
if retry > 0 then return retry end
local ticket = ARGV[2 * #KEYS + 1]
for i = 1, #KEYS do
    redis.call('ZADD', KEYS[i], now, ticket)
    redis.call('PEXPIRE', KEYS[i], tonumber(ARGV[2 * i]))
end
return 0
"""


class LoginLimitUnavailable(RuntimeError):
    """Authentication cannot use the configured shared counter."""


@dataclass(frozen=True)
class LoginAttempt:
    keys: tuple[str, str]
    ticket: str


class LoginAttemptBudget:
    def __init__(self, account_limit: int, account_window_s: int, ip_limit: int,
                 ip_window_s: int, *, require_shared: bool = False) -> None:
        self.limits = ((max(1, int(account_limit)), max(1, int(account_window_s))),
                       (max(1, int(ip_limit)), max(1, int(ip_window_s))))
        self.require_shared = require_shared
        self.redis: Any | None = None
        self._local: dict[str, dict[str, float]] = {}
        self._sweep_at = 0.0

    @staticmethod
    def _digest(value: str) -> str:
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    def keys(self, identity: str, source: str) -> tuple[str, str]:
        prefix = "nova:auth:login-attempt:v2:"
        return prefix + "account:" + self._digest(identity), prefix + "ip:" + self._digest(source)

    async def reserve(self, identity: str, source: str) -> LoginAttempt:
        attempt = LoginAttempt(self.keys(identity, source), uuid4().hex)
        if self.redis is None:
            if self.require_shared:
                raise LoginLimitUnavailable("Shared login budget is unavailable")
            retry = self._reserve_local(attempt)
        else:
            arguments = [value for limit, window in self.limits for value in (limit, window * 1000)]
            try:
                retry = int(await self.redis.eval(_RESERVE, 2, *attempt.keys, *arguments, attempt.ticket))
            except RedisError as error:
                raise LoginLimitUnavailable("Shared login budget is unavailable") from error
        if retry:
            raise LoginRateLimitError(retry)
        return attempt

    def _reserve_local(self, attempt: LoginAttempt) -> int:
        # No await between checking and reserving in the single-process local
        # fallback. Shared deployments must use Redis.
        now = monotonic()
        if now >= self._sweep_at:
            longest_window = max(window for _, window in self.limits)
            for key, bucket in list(self._local.items()):
                if not bucket or max(bucket.values()) <= now - longest_window:
                    self._local.pop(key)
            self._sweep_at = now + 60
        retry = 0
        for key, (limit, window) in zip(attempt.keys, self.limits, strict=True):
            bucket = self._local.setdefault(key, {})
            for ticket, timestamp in list(bucket.items()):
                if timestamp <= now - window:
                    del bucket[ticket]
            if len(bucket) >= limit:
                retry = max(retry, max(1, math.ceil(sorted(bucket.values())[-limit] + window - now)))
        if not retry:
            for key in attempt.keys:
                self._local[key][attempt.ticket] = now
        return retry

    async def accept(self, attempt: LoginAttempt) -> None:
        """Release this successful reservation without erasing other attempts."""
        if self.redis is None:
            for key in attempt.keys:
                if bucket := self._local.get(key):
                    bucket.pop(attempt.ticket, None)
            return
        try:
            async with self.redis.pipeline(transaction=True) as pipe:
                for key in attempt.keys:
                    pipe.zrem(key, attempt.ticket)
                await pipe.execute()
        except RedisError:
            # The login has already committed. At worst an individual
            # reservation counts until it expires.
            logger.warning("Could not release successful login reservation")
