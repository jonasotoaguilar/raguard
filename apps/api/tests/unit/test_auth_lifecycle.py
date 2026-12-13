"""Unit tests for the S7 request-time session stores (task T8, test-first).

``TokenRevocationStore`` and ``LoginThrottle`` hold the two pieces of session
state that must survive request boundaries: which token ids are revoked (for
their remaining lifetime) and how many times one account failed to log in
inside the lockout window.

The Redis path is exercised against an in-memory fake speaking the same
commands as the production backend (SET/EXISTS for revocation,
INCR/EXPIRE/TTL/DEL for failures), exactly like the F4 limiter tests. A
failure-injection fake covers the in-process bound that keeps both checks
working when Redis is unreachable — revocation is never silently lost and the
failure counter is never unlimited.
"""

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from raguard_api.auth.session_state import (
    LOCKOUT_FAILURES,
    LOCKOUT_WINDOW_SECONDS,
    LoginThrottle,
    TokenRevocationStore,
)

START = 1_000_000.0
REVOKED_KEY = "auth:revoked:"


class FakeRedis:
    """Async in-memory double for the small command set both stores use.

    Expiry is evaluated against the injected clock so TTL semantics (revocation
    lasting exactly the token's remaining lifetime, the lockout window ending)
    are observable instead of slept through.
    """

    def __init__(self, clock) -> None:
        self._clock = clock
        self.data: dict[str, tuple[Any, float | None]] = {}

    def _live(self, key: str) -> Any | None:
        entry = self.data.get(key)
        if entry is None:
            return None
        value, expires_at = entry
        if expires_at is not None and self._clock() >= expires_at:
            del self.data[key]
            return None
        return value

    async def set(self, key: str, value: Any, *, ex: int | None = None) -> bool:
        self.data[key] = (value, None if ex is None else self._clock() + ex)
        return True

    async def get(self, key: str) -> Any | None:
        return self._live(key)

    async def exists(self, key: str) -> int:
        return 1 if self._live(key) is not None else 0

    async def incr(self, key: str) -> int:
        value = int(self._live(key) or 0) + 1
        expires_at = self.data[key][1] if key in self.data else None
        self.data[key] = (str(value), expires_at)
        return value

    async def expire(self, key: str, ttl: int) -> bool:
        if key not in self.data:
            return False
        self.data[key] = (self.data[key][0], self._clock() + ttl)
        return True

    async def ttl(self, key: str) -> int:
        if key not in self.data:
            return -2
        expires_at = self.data[key][1]
        if expires_at is None:
            return -1
        return max(0, int(expires_at - self._clock()))

    async def delete(self, key: str) -> int:
        return 1 if self.data.pop(key, None) is not None else 0


class FailingRedis:
    """Backend double whose every command fails, forcing the in-process bound."""

    def __getattr__(self, _name):
        raise ConnectionError("redis down")


@pytest.fixture()
def clock():
    now = [START]
    return now, lambda: now[0]


def _revocation(redis, clock) -> TokenRevocationStore:
    return TokenRevocationStore(redis_client=redis, clock=clock[1])


def _throttle(redis, clock) -> LoginThrottle:
    return LoginThrottle(redis_client=redis, clock=clock[1])


def _expires_in(now: list[float], seconds: int) -> datetime:
    return datetime.fromtimestamp(now[0] + seconds, tz=UTC)


# --- Token revocation ---


async def test_revocation_lasts_for_the_token_remaining_lifetime(clock) -> None:
    now, tick = clock
    redis = FakeRedis(tick)
    store = _revocation(redis, clock)
    jti = uuid.uuid4().hex
    await store.revoke(jti=jti, expires_at=_expires_in(now, 120))
    assert await store.is_revoked(jti=jti) is True
    assert await redis.ttl(f"{REVOKED_KEY}{jti}") == 120
    # Never outlives the token: once it would be expired, nothing is stored.
    now[0] += 121
    assert await store.is_revoked(jti=jti) is False


async def test_revocation_is_scoped_to_one_token(clock) -> None:
    now, tick = clock
    store = _revocation(FakeRedis(tick), clock)
    revoked, untouched = uuid.uuid4().hex, uuid.uuid4().hex
    await store.revoke(jti=revoked, expires_at=_expires_in(now, 60))
    assert await store.is_revoked(jti=revoked) is True
    assert await store.is_revoked(jti=untouched) is False


async def test_revocation_of_an_already_expired_token_writes_nothing(clock) -> None:
    now, tick = clock
    redis = FakeRedis(tick)
    store = _revocation(redis, clock)
    jti = uuid.uuid4().hex
    await store.revoke(jti=jti, expires_at=_expires_in(now, -1))
    assert redis.data == {}
    assert await store.is_revoked(jti=jti) is False


async def test_revocation_survives_an_unreachable_backend(clock) -> None:
    now, _tick = clock
    store = _revocation(FailingRedis(), clock)
    jti = uuid.uuid4().hex
    await store.revoke(jti=jti, expires_at=_expires_in(now, 60))
    assert await store.is_revoked(jti=jti) is True
    now[0] += 61
    assert await store.is_revoked(jti=jti) is False


async def test_revocation_is_not_invented_when_the_backend_fails(clock) -> None:
    store = _revocation(FailingRedis(), clock)
    assert await store.is_revoked(jti=uuid.uuid4().hex) is False


# --- Per-account login lockout ---


async def test_lockout_after_five_failures_in_the_window(clock) -> None:
    assert (LOCKOUT_FAILURES, LOCKOUT_WINDOW_SECONDS) == (5, 900)
    throttle = _throttle(FakeRedis(clock[1]), clock)
    for _ in range(LOCKOUT_FAILURES - 1):
        await throttle.record_failure(account="alice@example.com")
        assert (await throttle.check(account="alice@example.com")).locked is False
    await throttle.record_failure(account="alice@example.com")
    decision = await throttle.check(account="alice@example.com")
    assert decision.locked is True
    assert decision.retry_after_seconds == LOCKOUT_WINDOW_SECONDS


async def test_lockout_ends_when_the_window_passes(clock) -> None:
    now, tick = clock
    throttle = _throttle(FakeRedis(tick), clock)
    for _ in range(LOCKOUT_FAILURES):
        await throttle.record_failure(account="alice@example.com")
    assert (await throttle.check(account="alice@example.com")).locked is True
    now[0] += LOCKOUT_WINDOW_SECONDS + 1
    assert (await throttle.check(account="alice@example.com")).locked is False


async def test_lockout_is_isolated_per_account(clock) -> None:
    throttle = _throttle(FakeRedis(clock[1]), clock)
    for _ in range(LOCKOUT_FAILURES):
        await throttle.record_failure(account="alice@example.com")
    assert (await throttle.check(account="alice@example.com")).locked is True
    assert (await throttle.check(account="bob@example.com")).locked is False


async def test_a_successful_login_clears_the_failure_count(clock) -> None:
    throttle = _throttle(FakeRedis(clock[1]), clock)
    for _ in range(LOCKOUT_FAILURES - 1):
        await throttle.record_failure(account="alice@example.com")
    await throttle.clear(account="alice@example.com")
    assert (await throttle.check(account="alice@example.com")).locked is False
    # The counter restarted: four fresh failures are still below the threshold.
    for _ in range(LOCKOUT_FAILURES - 1):
        await throttle.record_failure(account="alice@example.com")
    assert (await throttle.check(account="alice@example.com")).locked is False


async def test_lockout_survives_an_unreachable_backend(clock) -> None:
    throttle = _throttle(FailingRedis(), clock)
    for _ in range(LOCKOUT_FAILURES):
        await throttle.record_failure(account="alice@example.com")
    decision = await throttle.check(account="alice@example.com")
    assert decision.locked is True  # never unlimited without Redis
    assert decision.retry_after_seconds >= 1


async def test_account_key_never_stores_the_raw_email(clock) -> None:
    redis = FakeRedis(clock[1])
    throttle = _throttle(redis, clock)
    await throttle.record_failure(account="alice@example.com")
    keys = list(redis.data)
    assert keys, "a failure must be counted"
    assert all("alice@example.com" not in key for key in keys)
