"""Shared integration-test fixtures: disposable migrated PostgreSQL databases (task 1.6).

Every test that needs a real database gets a fresh, function-scoped database
created by this fixture, migrated to head via Alembic, and dropped afterwards —
isolation is per test, never shared.

The Redis-backed session state (S7 revocation list and per-account login
lockout) and the rate-limit buckets (F4) are deliberately out of the database's
reach: they live for minutes to hours by design, so they are cleared around
each integration test instead.
"""

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from raguard_api.auth.session_state import LOCKOUT_KEY_PREFIX, REVOCATION_KEY_PREFIX
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

API_DIR = Path(__file__).resolve().parents[1]

# Same precedence as the production session-state builders
# (``raguard_api.auth.session_state._redis_client``): an explicit rate-limit
# Redis wins, otherwise the job-queue Redis holds both stores. Read from the
# environment rather than a ``Settings`` instance so the fixture works without
# the rest of the application configuration (a required JWT secret).
SESSION_STATE_REDIS_URL = (
    os.environ.get("RATE_LIMIT_REDIS_URL")
    or os.environ.get("JOB_QUEUE_REDIS_URL")
    or "redis://127.0.0.1:6379/0"
)
# Key prefix of the F4 sliding-window buckets (``raguard_api.ratelimit._key``).
RATELIMIT_KEY_PREFIX = "ratelimit:"


def _test_admin_url() -> str:
    """Admin URL from TEST_DATABASE_URL or the local compose POSTGRES_* defaults."""
    url = os.environ.get("TEST_DATABASE_URL")
    if url:
        return url
    user = os.environ.get("POSTGRES_USER", "raguard")
    password = os.environ.get("POSTGRES_PASSWORD", "change-me")
    host = os.environ.get("POSTGRES_HOST", "127.0.0.1")
    port = os.environ.get("POSTGRES_PORT", "5432")
    database = os.environ.get("POSTGRES_DB", "raguard")
    return f"postgresql+psycopg://{user}:{password}@{host}:{port}/{database}"


def _with_database(admin_url: str, database_name: str) -> str:
    base, _slash, _db = admin_url.rpartition("/")
    return f"{base}/{database_name}"


@dataclass
class MigratedDatabase:
    """A disposable database migrated to head, with an Alembic runner bound to it."""

    engine: AsyncEngine
    session_factory: async_sessionmaker
    database_name: str

    async def alembic(self, direction: str, revision: str) -> None:
        """Run an Alembic upgrade/downgrade against this database."""
        cfg = Config(str(API_DIR / "alembic.ini"))
        # str(engine.url) masks the password; render explicitly for the option.
        cfg.set_main_option("sqlalchemy.url", self.engine.url.render_as_string(hide_password=False))
        fn = command.upgrade if direction == "up" else command.downgrade
        await asyncio.to_thread(fn, cfg, revision)


@pytest.fixture
async def migrated_db() -> AsyncIterator[MigratedDatabase]:
    """Yield a fresh migrated database per test and drop it afterwards."""
    admin_url = _test_admin_url()
    database_name = f"raguard_test_{uuid.uuid4().hex[:12]}"
    admin_engine = create_async_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        async with admin_engine.connect() as conn:
            await conn.execute(text(f'CREATE DATABASE "{database_name}"'))
    except OperationalError as exc:
        pytest.skip(f"PostgreSQL unavailable ({exc.__class__.__name__}); start the local stack")
    finally:
        await admin_engine.dispose()

    engine = create_async_engine(_with_database(admin_url, database_name))
    database = MigratedDatabase(
        engine=engine,
        session_factory=async_sessionmaker(engine, expire_on_commit=False),
        database_name=database_name,
    )
    try:
        await database.alembic("up", "head")
        yield database
    finally:
        await engine.dispose()
        admin_engine = create_async_engine(admin_url, isolation_level="AUTOCOMMIT")
        try:
            async with admin_engine.connect() as conn:
                await conn.execute(text(f'DROP DATABASE IF EXISTS "{database_name}" WITH (FORCE)'))
        finally:
            await admin_engine.dispose()


async def _clear_shared_redis_state() -> None:
    """Drop the shared request state; do nothing when Redis is down.

    Covers the S7 stores (``auth:revoked:*``, ``auth:login_failures:*``) and the
    F4 per-IP/per-user sliding-window buckets (``ratelimit:*``, see
    ``raguard_api.ratelimit._key``). All three are keyed only by the account, the
    token id or the subject and the bucket time, so state written by one test is
    still there for the next one that uses the same account or the same client
    address, and a later test with a smaller budget then sees ``429`` instead of
    its own expected status.

    Redis is optional for this suite (every store degrades to an in-process
    bound), so an unreachable backend or a missing client library is silently
    ignored rather than failing or skipping the test.
    """
    try:
        import redis.asyncio as redis_async
    except ImportError:
        return
    client = redis_async.from_url(SESSION_STATE_REDIS_URL)
    try:
        await client.ping()
        for prefix in (REVOCATION_KEY_PREFIX, LOCKOUT_KEY_PREFIX, RATELIMIT_KEY_PREFIX):
            keys = [key async for key in client.scan_iter(match=f"{prefix}*", count=500)]
            if keys:
                await client.delete(*keys)
    except Exception:
        return
    finally:
        await client.aclose()


@pytest.fixture(autouse=True)
async def isolated_redis_state(request: pytest.FixtureRequest) -> AsyncIterator[None]:
    """Start and end each integration test with no leftover Redis state.

    The lockout counter and the revocation list outlive a test by design (15
    minutes and the token lifetime), and a rate-limit bucket lasts its whole
    window, so without this a later test inherits an earlier test's failures and
    spent budget. Only integration tests touch external services, so unit tests
    pay nothing here.
    """
    if request.node.get_closest_marker("integration") is None:
        yield
        return
    await _clear_shared_redis_state()
    yield
    await _clear_shared_redis_state()
