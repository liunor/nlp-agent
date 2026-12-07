from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import os
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from server.web.auth import AuthenticationError, LoginRateLimitError, SameOriginSessionAuth
from server.web.database_auth import DatabaseSessionAuth
from server.web.login_budget import LoginAttemptBudget, LoginLimitUnavailable


@pytest.mark.asyncio
async def test_concurrent_login_reserves_only_five_password_checks_for_one_account(monkeypatch):
    class Factory:
        @asynccontextmanager
        async def begin(self):
            yield self

        async def scalar(self, _query):
            return SimpleNamespace(id="fixture", status="active", password_hash="fixture-hash")

    auth = DatabaseSessionAuth(max_login_attempts=5, max_ip_login_attempts=100)
    hash_calls = 0
    started = asyncio.Event()
    finish = asyncio.Event()

    async def verify(*_args):
        nonlocal hash_calls
        hash_calls += 1
        if hash_calls == 5:
            started.set()
        await finish.wait()
        return False

    monkeypatch.setattr(auth, "_verify_login_password", verify)
    tasks = [asyncio.create_task(
        auth.login(Factory(), "fixture" if n % 2 else "Fixture@Example.com", "fixture-password",
                   client_key=f"192.0.2.{n + 1}")
    ) for n in range(12)]
    try:
        await asyncio.wait_for(started.wait(), 2)
    finally:
        finish.set()
        results = await asyncio.gather(*tasks, return_exceptions=True)
    assert hash_calls == 5
    assert sum(type(result) is AuthenticationError for result in results) == 5
    assert sum(isinstance(result, LoginRateLimitError) for result in results) == 7


@pytest.mark.asyncio
async def test_success_only_releases_own_reservation_and_shared_source_is_bounded():
    budget = LoginAttemptBudget(5, 300, 3, 900)
    await budget.reserve("account:fixture", "same-source")
    success = await budget.reserve("account:fixture", "same-source")
    await budget.accept(success)
    await budget.reserve("account:other", "same-source")
    await budget.reserve("account:third", "same-source")
    with pytest.raises(LoginRateLimitError):
        await budget.reserve("account:additional", "same-source")
    await budget.reserve("account:additional", "different-source")


@pytest.mark.asyncio
async def test_window_expiry_and_shared_store_requirement(monkeypatch):
    import server.web.login_budget as module

    now = [0.0]
    monkeypatch.setattr(module, "monotonic", lambda: now[0])
    budget = LoginAttemptBudget(1, 5, 2, 10)
    await budget.reserve("account:x", "source")
    with pytest.raises(LoginRateLimitError) as blocked:
        await budget.reserve("account:x", "different-source")
    assert blocked.value.retry_after_s == 5
    now[0] = 5
    await budget.reserve("account:x", "source")
    with pytest.raises(LoginRateLimitError):
        await budget.reserve("account:y", "source")
    now[0] = 10
    await budget.reserve("account:y", "source")
    with pytest.raises(LoginLimitUnavailable):
        await LoginAttemptBudget(1, 5, 2, 10, require_shared=True).reserve("account:x", "source")


@pytest.mark.asyncio
async def test_public_app_hides_docs_and_returns_http_429():
    from server.web.app import create_app

    class LimitedAuth(SameOriginSessionAuth):
        def login(self, *args, **kwargs):
            raise LoginRateLimitError(42)

    app = create_app(auth=LimitedAuth(secret="only-for-offline-tests", allowed_origins=["http://testserver"]),
                     allowed_hosts=["testserver"])
    app.state.gateway = SimpleNamespace(authorization_session_factory=None)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        for route in ("/api/docs", "/api/openapi.json", "/api/redoc", "/docs/oauth2-redirect"):
            assert (await client.get(route)).status_code == 404
        response = await client.post("/api/v1/auth/login", json={"username": "learner", "password": "irrelevant"},
                                     headers={"Origin": "http://testserver"})
    assert response.status_code == 429
    assert response.json()["code"] == "login_rate_limited"
    assert response.json()["retry_after_s"] == 42
    assert response.headers["Retry-After"] == "42"
    assert "set-cookie" not in response.headers


@pytest.mark.asyncio
async def test_shared_redis_reservation_is_atomic_across_workers():
    url = os.environ.get("TEST_AUTH_REDIS_URL")
    if not url:
        pytest.skip("requires an isolated rehearsal Redis")
    from redis.asyncio import Redis

    first, second = LoginAttemptBudget(5, 60, 100, 120), LoginAttemptBudget(5, 60, 100, 120)
    first.redis = second.redis = redis = Redis.from_url(url)
    identity, source = str(uuid4()), str(uuid4())
    keys = first.keys(identity, source)
    try:
        outcomes = await asyncio.gather(*(
            (first if n % 2 else second).reserve(identity, source) for n in range(12)
        ), return_exceptions=True)
        accepted = [outcome for outcome in outcomes if not isinstance(outcome, BaseException)]
        assert len(accepted) == 5
        assert sum(isinstance(outcome, LoginRateLimitError) for outcome in outcomes) == 7
        assert await redis.zcard(keys[0]) == await redis.zcard(keys[1]) == 5
        assert 1 <= await redis.ttl(keys[0]) <= 60
        await second.accept(accepted[0])
        assert await redis.zcard(keys[0]) == await redis.zcard(keys[1]) == 4
    finally:
        await redis.delete(*keys)
        await redis.aclose()
