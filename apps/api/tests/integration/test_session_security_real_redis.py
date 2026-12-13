"""Integration tests: session lifecycle and audit durability against real Redis (S7, S1).

Real-Redis companion to ``test_auth_lifecycle_api.py``, which exercises the
in-process degradation bound with injected fake stores. Here the stores are the
production ones talking to a live Redis, and every test builds the application
twice with ``create_app`` so two independent ``app.state`` instances exist: that
is the multi-worker shape, and the only way to show that a logout or a lockout
is carried by the shared store instead of by process-local memory.

Redis is required. When it is unreachable each test skips explicitly — never a
silent pass — mirroring ``test_ratelimit_redis.py``; start the disposable
container with:

    docker run -d --rm --name raguard-redis-verify -p 127.0.0.1:6379:6379 \
        redis:8.10.0-alpine

The shared ``auth:*`` keys are cleared around every integration test by
``apps/api/tests/conftest.py``; ``REDIS_URL`` below follows the same
environment precedence as that fixture, so the app writes to the database the
fixture cleans.
"""

import os
import uuid

import pytest
import redis.asyncio as redis_async
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from raguard_api.audit import AuditEvent
from raguard_api.auth.jwt import create_access_token, decode_access_token
from raguard_api.auth.passwords import hash_password
from raguard_api.auth.session_state import LOCKOUT_KEY_PREFIX, REVOCATION_KEY_PREFIX
from raguard_api.config import Settings
from raguard_api.identity.models import Membership, Role, Tenant, User
from raguard_api.main import create_app
from sqlalchemy import func, select, text

pytestmark = pytest.mark.integration

JWT_SECRET = "test-secret-0123456789abcdef1234"
ORIGIN = "http://localhost:5173"
EMAIL = "alice@example.com"
GHOST_EMAIL = "ghost@example.com"
PASSWORD = "s3cret-password"
NEW_EMAIL = "created-by-admin@example.com"
NEW_PASSWORD = "brand-new-password-1"
COOKIE = "raguard_session"
PROTECTED = "/api/org/users"
ADMIN_ROLE = "admin"
MEMBER_ROLE = "member"
ALL_CAPABILITIES = [
    "org.settings.manage",
    "users.manage",
    "documents.manage",
    "corpus.view",
    "chat.use",
]
# Same precedence as apps/api/tests/conftest.py, which clears this state.
REDIS_URL = (
    os.environ.get("RATE_LIMIT_REDIS_URL")
    or os.environ.get("JOB_QUEUE_REDIS_URL")
    or "redis://127.0.0.1:6379/0"
)


def _settings() -> Settings:
    return Settings(
        jwt_secret=JWT_SECRET,
        allowed_origins=[ORIGIN],
        session_cookie_secure=False,
        job_queue_redis_url=REDIS_URL,
    )


async def _redis_available() -> bool:
    try:
        client = redis_async.from_url(REDIS_URL)
        try:
            await client.ping()
        finally:
            await client.aclose()
    except Exception:
        return False
    return True


async def _make_app(db) -> tuple[FastAPI, Settings]:
    """One independent ``create_app`` composition with its own ``app.state``."""
    if not await _redis_available():
        pytest.skip("Redis unavailable; start the disposable raguard-redis-verify container")
    settings = _settings()
    return create_app(settings=settings, session_factory=db.session_factory), settings


def _client(app: FastAPI, *, raise_app_exceptions: bool = True) -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=raise_app_exceptions),
        base_url="http://testserver",
    )


def _headers(token: str | None = None, *, origin: bool = False) -> dict[str, str]:
    headers: dict[str, str] = {}
    if token is not None:
        headers["Cookie"] = f"{COOKIE}={token}"
    if origin:
        headers["Origin"] = ORIGIN
    return headers


async def _login(client: AsyncClient, *, email: str = EMAIL, password: str = PASSWORD):
    return await client.post(
        "/api/auth/login",
        json={"email": email, "password": password},
        headers=_headers(origin=True),
    )


def _cookie_token(response) -> str:
    return response.headers["set-cookie"].split(";", 1)[0].split("=", 1)[1]


def _token(settings: Settings, ids: dict[str, uuid.UUID]) -> str:
    return create_access_token(user_id=ids["user"], tenant_id=ids["tenant"], settings=settings)


async def _seed(db) -> dict[str, uuid.UUID]:
    """One account with one membership whose role holds every capability."""
    async with db.session_factory() as session:
        user = User(email=EMAIL, password_hash=hash_password(PASSWORD))
        session.add(user)
        tenant = Tenant(name="Tenant")
        session.add(tenant)
        await session.flush()
        admin_role = Role(tenant_id=tenant.id, name=ADMIN_ROLE, capabilities=ALL_CAPABILITIES)
        member_role = Role(tenant_id=tenant.id, name=MEMBER_ROLE, capabilities=["corpus.view"])
        session.add_all([admin_role, member_role])
        await session.flush()
        session.add(Membership(tenant_id=tenant.id, user_id=user.id, role_id=admin_role.id))
        await session.commit()
        return {
            "user": user.id,
            "tenant": tenant.id,
            "admin_role": admin_role.id,
            "member_role": member_role.id,
        }


async def _redis_keys(prefix: str) -> list[str]:
    client = redis_async.from_url(REDIS_URL)
    try:
        return [key async for key in client.scan_iter(match=f"{prefix}*", count=500)]
    finally:
        await client.aclose()


async def _redis_has(key: str) -> bool:
    client = redis_async.from_url(REDIS_URL)
    try:
        return bool(await client.exists(key))
    finally:
        await client.aclose()


async def _audit_count(db) -> int:
    async with db.session_factory() as session:
        return (await session.execute(select(func.count()).select_from(AuditEvent))).scalar_one()


# --- POST /api/auth/logout: revocation is shared through Redis ---


async def test_logout_revokes_the_token_in_the_first_and_the_second_instance(
    migrated_db,
) -> None:
    """S7: a revoked token is refused by the next request in every instance.

    The first instance would refuse it from its own in-process bound alone; the
    second instance never served the logout, so its refusal can only come from
    the shared Redis entry — this is what proves revocation is cluster-wide
    rather than process-local.
    """
    await _seed(migrated_db)
    first_app, settings = await _make_app(migrated_db)
    second_app, _other_settings = await _make_app(migrated_db)
    async with _client(first_app) as first, _client(second_app) as second:
        token = _cookie_token(await _login(first))
        assert (await first.get(PROTECTED, headers=_headers(token))).status_code == 200
        assert (await second.get(PROTECTED, headers=_headers(token))).status_code == 200
        logout = await first.post("/api/auth/logout", headers=_headers(token, origin=True))
        assert logout.status_code == 200
        revoked_here = await first.get(PROTECTED, headers=_headers(token))
        revoked_there = await second.get(PROTECTED, headers=_headers(token))

    assert revoked_here.status_code == 401
    assert revoked_here.json()["error"]["code"] == "authentication_failed"
    assert revoked_there.status_code == 401
    assert revoked_there.json()["error"]["code"] == "authentication_failed"
    jti = decode_access_token(token, settings).jti
    assert await _redis_has(f"{REVOCATION_KEY_PREFIX}{jti}")


# --- Per-account login lockout on the shared counter ---


async def test_five_failed_logins_lock_the_account(migrated_db) -> None:
    """S7: the fifth failure is still a 401; the lock applies to later attempts.

    The counter starts at zero, so five failures legitimate five 401 answers and
    the sixth attempt is the first that meets the lock — a 429 carrying an
    integer ``Retry-After`` for the remaining window rather than a 401.
    """
    await _seed(migrated_db)
    app, _settings_used = await _make_app(migrated_db)
    async with _client(app) as client:
        for attempt in range(1, 6):
            failed = await _login(client, password="wrong-password")
            assert failed.status_code == 401, f"failure {attempt} must still be a 401"
        locked = await _login(client)

    assert locked.status_code == 429
    assert locked.json()["error"]["code"] == "rate_limited"
    retry_after = locked.headers["Retry-After"]
    assert retry_after.isdigit()
    assert 1 <= int(retry_after) <= 15 * 60
    assert "set-cookie" not in locked.headers


async def test_successful_login_clears_the_shared_counter(migrated_db) -> None:
    """S7: a success before the threshold deletes the key, so counting restarts."""
    await _seed(migrated_db)
    app, _settings_used = await _make_app(migrated_db)
    async with _client(app) as client:
        for _ in range(4):
            assert (await _login(client, password="wrong-password")).status_code == 401
        assert await _redis_keys(LOCKOUT_KEY_PREFIX) != []

        assert (await _login(client)).status_code == 200
        assert await _redis_keys(LOCKOUT_KEY_PREFIX) == []

        for _ in range(5):
            assert (await _login(client, password="wrong-password")).status_code == 401
        locked = await _login(client)

    # A fresh run of five failures could only be counted from a cleared
    # counter; had the earlier four survived, the second attempt would lock.
    assert locked.status_code == 429


async def test_unknown_and_existing_accounts_are_indistinguishable(migrated_db) -> None:
    """S7: neither failure nor lock tells an unknown address from a real one."""
    await _seed(migrated_db)
    app, _settings_used = await _make_app(migrated_db)
    async with _client(app) as client:
        existing = await _login(client, password="wrong-password")
        unknown = await _login(client, email=GHOST_EMAIL, password="wrong-password")
        for _ in range(4):
            await _login(client, password="wrong-password")
            await _login(client, email=GHOST_EMAIL, password="wrong-password")
        locked_existing = await _login(client, password="wrong-password")
        locked_unknown = await _login(client, email=GHOST_EMAIL, password="wrong-password")

    assert existing.status_code == unknown.status_code == 401
    assert existing.content == unknown.content
    assert locked_existing.status_code == locked_unknown.status_code == 429
    assert locked_existing.content == locked_unknown.content
    # Same lock state, so the retry hint can only differ within clock resolution.
    retry_hints = [
        int(locked_existing.headers["Retry-After"]),
        int(locked_unknown.headers["Retry-After"]),
    ]
    assert all(hint >= 1 for hint in retry_hints)
    assert abs(retry_hints[0] - retry_hints[1]) <= 1
    for response in (existing, unknown, locked_existing, locked_unknown):
        assert EMAIL not in response.text
        assert GHOST_EMAIL not in response.text


# --- Audit trail durability (S1) ---


async def test_rejected_mutations_leave_the_audit_trail_unchanged(migrated_db) -> None:
    """S1: a refused privileged mutation and a duplicate email write no row."""
    ids = await _seed(migrated_db)
    app, settings = await _make_app(migrated_db)
    headers = _headers(_token(settings, ids))
    async with _client(app) as client:
        rejected = await client.patch(
            f"/api/org/roles/{ids['member_role']}",
            json={"capabilities": ["delete.everything"]},
            headers=headers,
        )
        duplicate = await client.post(
            "/api/org/users",
            json={"email": EMAIL, "password": NEW_PASSWORD, "role_id": str(ids["admin_role"])},
            headers=headers,
        )

    assert rejected.status_code == 400
    assert duplicate.status_code == 409
    assert duplicate.json()["error"] == {
        "code": "conflict",
        "message": "email already registered",
    }
    assert await _audit_count(migrated_db) == 0
    # The rejected input changed nothing it would have mutated either.
    async with migrated_db.session_factory() as session:
        role = await session.get(Role, ids["member_role"])
        assert role.capabilities == ["corpus.view"]
        users = (await session.execute(select(User.id).where(User.email == EMAIL))).scalars().all()
    assert len(users) == 1


async def test_audit_insert_failure_fails_the_mutation_and_rolls_it_back(migrated_db) -> None:
    """S1: no silent audit loss — an unrecordable mutation does not happen.

    With the ``audit_events`` table unavailable the ``user.created`` row cannot
    be written, so the request answers 500 and the user inserted in the same
    transaction is rolled back with it.
    """
    ids = await _seed(migrated_db)
    app, settings = await _make_app(migrated_db)
    async with migrated_db.engine.begin() as conn:
        await conn.execute(text("ALTER TABLE audit_events RENAME TO audit_events_probe"))
    async with _client(app, raise_app_exceptions=False) as client:
        response = await client.post(
            "/api/org/users",
            json={"email": NEW_EMAIL, "password": NEW_PASSWORD, "role_id": str(ids["admin_role"])},
            headers=_headers(_token(settings, ids)),
        )

    assert response.status_code == 500
    assert response.json()["error"]["code"] == "internal_error"
    async with migrated_db.session_factory() as session:
        created = (
            (await session.execute(select(User.id).where(User.email == NEW_EMAIL))).scalars().all()
        )
    assert created == []
