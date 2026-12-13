"""Request-time session state with safe degradation (S7).

Two pieces of session state must outlive a single request and be visible to
every worker serving it:

* the revocation list — ``POST /api/auth/logout`` records the presented token's
  ``jti`` for exactly that token's remaining lifetime, and the shared identity
  dependency refuses a revoked token on every authenticated request;
* the per-account failed-login counter — five failures inside fifteen minutes
  lock further login attempts for that account, independently of the per-IP
  bucket in :mod:`raguard_api.ratelimit`, and a successful login clears it.

Production keeps both in Redis (``SET ... EX``/``EXISTS`` and
``INCR``/``EXPIRE``/``TTL``/``DEL``): the TTL is what makes a revocation last
until the token would have expired and no longer, and what bounds the lockout
window. When Redis is unreachable — or no client is configured — each check
degrades to an in-process bound instead of becoming unlimited, exactly like the
F4 limiter: a logout stays effective in the process that served it and the
failure counter keeps counting, with a warning logged at most once a minute so
an outage cannot flood the log.

The residual risk is stated rather than hidden: while Redis is down, a
revocation recorded by one worker is not seen by its siblings, so a revoked
token can still authenticate there. Redis is the store that makes revocation
cluster-wide; the in-process bound only guarantees it is never silently lost.

The account identifier is digested before it becomes a key, so an email address
is never written to Redis or held in another process's memory.
"""

import hashlib
import logging
import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from raguard_api.config import Settings

logger = logging.getLogger(__name__)

REVOCATION_KEY_PREFIX = "auth:revoked:"
LOCKOUT_KEY_PREFIX = "auth:login_failures:"
# Spec S7: five failed logins within fifteen minutes lock the account.
LOCKOUT_FAILURES = 5
LOCKOUT_WINDOW_SECONDS = 15 * 60
_WARN_INTERVAL_SECONDS = 60


@dataclass(frozen=True)
class LockoutDecision:
    locked: bool
    retry_after_seconds: int


class RevocationStore(Protocol):
    """Injectable contract; the identity dependency and tests program to this."""

    async def revoke(self, *, jti: str, expires_at: datetime) -> None: ...

    async def is_revoked(self, *, jti: str) -> bool: ...


class LoginThrottleProtocol(Protocol):
    """Injectable contract for the per-account failed-login counter."""

    async def check(self, *, account: str) -> LockoutDecision: ...

    async def record_failure(self, *, account: str) -> None: ...

    async def clear(self, *, account: str) -> None: ...


def _lockout_key(account: str) -> str:
    digest = hashlib.sha256(account.encode("utf-8")).hexdigest()
    return f"{LOCKOUT_KEY_PREFIX}{digest}"


class _BestEffortRedis:
    """Shared plumbing: a clock, a Redis client, and one warning per interval."""

    def __init__(
        self, *, redis_client: Any | None, clock: Callable[[], float] | None = None
    ) -> None:
        self._redis = redis_client
        self._clock: Callable[[], float] = clock or time.time
        self._warned_at: float | None = None

    def _degraded(self, exc: Exception | None) -> None:
        now = self._clock()
        if self._warned_at is not None and now - self._warned_at < _WARN_INTERVAL_SECONDS:
            return
        reason = "no Redis backend configured" if exc is None else f"Redis backend failed ({exc!r})"
        logger.warning("%s; session state stays in-process for this worker", reason)
        self._warned_at = now


class TokenRevocationStore(_BestEffortRedis):
    """Revoked token ids, kept until each token's own expiry."""

    def __init__(
        self, *, redis_client: Any | None, clock: Callable[[], float] | None = None
    ) -> None:
        super().__init__(redis_client=redis_client, clock=clock)
        self._local: dict[str, float] = {}

    async def revoke(self, *, jti: str, expires_at: datetime) -> None:
        now = self._clock()
        ttl = math.ceil(expires_at.timestamp() - now)
        if ttl < 1:
            # Already expired: verification rejects it without any lookup, so
            # there is nothing to remember and nothing to keep alive.
            return
        # Recorded in-process first and unconditionally: the revocation is never
        # lost because the shared store happened to be down for this one call.
        self._prune(now)
        self._local[jti] = now + ttl
        if self._redis is None:
            self._degraded(None)
            return
        try:
            await self._redis.set(f"{REVOCATION_KEY_PREFIX}{jti}", "1", ex=ttl)
        except Exception as exc:
            self._degraded(exc)

    async def is_revoked(self, *, jti: str) -> bool:
        now = self._clock()
        self._prune(now)
        if jti in self._local:
            return True
        if self._redis is None:
            self._degraded(None)
            return False
        try:
            return bool(await self._redis.exists(f"{REVOCATION_KEY_PREFIX}{jti}"))
        except Exception as exc:
            self._degraded(exc)
            return False

    def _prune(self, now: float) -> None:
        expired = [jti for jti, deadline in self._local.items() if deadline <= now]
        for jti in expired:
            del self._local[jti]


class LoginThrottle(_BestEffortRedis):
    """Per-account failed-login counter over a fixed lockout window.

    The counter is created by the first failure and expires ``window_seconds``
    later, so the window never slides forward under an attacker's retries. A
    locked state is the union of what the shared store and this process know,
    which can only lock earlier, never later.
    """

    def __init__(
        self,
        *,
        redis_client: Any | None,
        max_failures: int = LOCKOUT_FAILURES,
        window_seconds: int = LOCKOUT_WINDOW_SECONDS,
        clock: Callable[[], float] | None = None,
    ) -> None:
        super().__init__(redis_client=redis_client, clock=clock)
        self._max_failures = max_failures
        self._window = window_seconds
        self._local: dict[str, tuple[int, float]] = {}

    async def check(self, *, account: str) -> LockoutDecision:
        key = _lockout_key(account)
        now = self._clock()
        self._prune(now)
        local_entry = self._local.get(key)
        if local_entry is not None and local_entry[0] >= self._max_failures:
            return LockoutDecision(
                locked=True, retry_after_seconds=max(1, math.ceil(local_entry[1] - now))
            )
        if self._redis is None:
            self._degraded(None)
            return LockoutDecision(locked=False, retry_after_seconds=0)
        try:
            count = int(await self._redis.get(key) or 0)
            ttl = int(await self._redis.ttl(key))
        except Exception as exc:
            self._degraded(exc)
            return LockoutDecision(locked=False, retry_after_seconds=0)
        if count < self._max_failures:
            return LockoutDecision(locked=False, retry_after_seconds=0)
        # A positive TTL is the remaining window; a lost key or a key without
        # expiry can only report the full window rather than promise less.
        return LockoutDecision(locked=True, retry_after_seconds=ttl if ttl >= 1 else self._window)

    async def record_failure(self, *, account: str) -> None:
        key = _lockout_key(account)
        now = self._clock()
        self._prune(now)
        count, expires_at = self._local.get(key, (0, 0.0))
        self._local[key] = (
            (count + 1, now + self._window) if count == 0 else (count + 1, expires_at)
        )
        if self._redis is None:
            self._degraded(None)
            return
        try:
            if int(await self._redis.incr(key)) == 1:
                await self._redis.expire(key, self._window)
        except Exception as exc:
            self._degraded(exc)

    async def clear(self, *, account: str) -> None:
        key = _lockout_key(account)
        self._local.pop(key, None)
        if self._redis is None:
            self._degraded(None)
            return
        try:
            await self._redis.delete(key)
        except Exception as exc:
            self._degraded(exc)

    def _prune(self, now: float) -> None:
        expired = [key for key, (_count, deadline) in self._local.items() if deadline <= now]
        for key in expired:
            del self._local[key]


def _redis_client(settings: Settings) -> Any | None:
    """Lazily build the Redis client from settings (never connected here).

    Same URL precedence as the F4 limiter: an explicit rate-limit Redis wins,
    otherwise the job-queue Redis is reused. Import or configuration failures
    leave the client ``None``, which degrades to the in-process bound.
    """
    url = settings.rate_limit_redis_url or settings.job_queue_redis_url
    try:
        import redis.asyncio as redis_async

        return redis_async.from_url(url)
    except Exception as exc:  # pragma: no cover - import-time only
        logger.warning("Redis client unavailable (%r); session state stays in-process", exc)
        return None


def build_token_revocation_store(settings: Settings) -> TokenRevocationStore:
    return TokenRevocationStore(redis_client=_redis_client(settings))


def build_login_throttle(settings: Settings) -> LoginThrottle:
    return LoginThrottle(redis_client=_redis_client(settings))
