"""Integration tests: session lifecycle and per-account login lockout (S7, task T8).

Runs the real ``create_app`` composition against a disposable migrated
PostgreSQL. Redis is not required: both request-time stores degrade to their
in-process bound exactly as the F4 limiter does, and that is the path these
tests exercise end to end instead of skipping. A revoked token must never
authenticate — revocation lives only in the shared identity dependency, so an
existing protected route (``GET /api/org/users``) proves it without any
per-route wiring.
"""

import uuid

import pytest
from httpx import ASGITransport, AsyncClient
from raguard_api.auth.jwt import decode_access_token
from raguard_api.auth.passwords import hash_password
from raguard_api.config import Settings
from raguard_api.identity.models import Membership, Role, Tenant, User
from raguard_api.main import create_app

pytestmark = pytest.mark.integration

JWT_SECRET = "test-secret-0123456789abcdef1234"
ORIGIN = "http://localhost:5173"
EMAIL = "alice@example.com"
GHOST_EMAIL = "ghost@example.com"
PASSWORD = "s3cret-password"
COOKIE = "raguard_session"
PROTECTED = "/api/org/users"


def _make_app(db, **overrides):
    settings = Settings(
        jwt_secret=JWT_SECRET,
        allowed_origins=[ORIGIN],
        session_cookie_secure=False,
        **overrides,
    )
    return create_app(settings=settings, session_factory=db.session_factory), settings


async def _seed(db) -> uuid.UUID:
    """One user with exactly one membership holding ``users.manage``."""
    async with db.session_factory() as session:
        user = User(email=EMAIL, password_hash=hash_password(PASSWORD))
        session.add(user)
        await session.flush()
        tenant = Tenant(name="Tenant")
        session.add(tenant)
        await session.flush()
        role = Role(tenant_id=tenant.id, name="admin", capabilities=["users.manage"])
        session.add(role)
        await session.flush()
        session.add(Membership(tenant_id=tenant.id, user_id=user.id, role_id=role.id))
        await session.commit()
        return tenant.id


def _client(app) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver")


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


# --- POST /api/auth/refresh ---


async def test_refresh_issues_a_usable_new_token(migrated_db) -> None:
    tenant_id = await _seed(migrated_db)
    app, settings = _make_app(migrated_db)
    async with _client(app) as client:
        first = _cookie_token(await _login(client))
        refreshed = await client.post("/api/auth/refresh", headers=_headers(first, origin=True))
        assert refreshed.status_code == 200
        second = _cookie_token(refreshed)
        assert second != first
        claims = decode_access_token(second, settings)
        assert claims.tid == tenant_id
        # The new token authenticates a real protected route.
        assert (await client.get(PROTECTED, headers=_headers(second))).status_code == 200


async def test_refresh_rejects_a_revoked_token(migrated_db) -> None:
    await _seed(migrated_db)
    app, _settings = _make_app(migrated_db)
    async with _client(app) as client:
        token = _cookie_token(await _login(client))
        assert (
            await client.post("/api/auth/logout", headers=_headers(token, origin=True))
        ).status_code == 200
        response = await client.post("/api/auth/refresh", headers=_headers(token, origin=True))
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "authentication_failed"
    assert "set-cookie" not in response.headers


async def test_refresh_rejects_a_garbage_token(migrated_db) -> None:
    app, _settings = _make_app(migrated_db)
    async with _client(app) as client:
        response = await client.post(
            "/api/auth/refresh", headers=_headers("not-a-jwt", origin=True)
        )
        missing = await client.post("/api/auth/refresh", headers=_headers(origin=True))
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "authentication_failed"
    assert missing.status_code == 401


async def test_refresh_rejects_a_foreign_origin(migrated_db) -> None:
    await _seed(migrated_db)
    app, _settings = _make_app(migrated_db)
    async with _client(app) as client:
        token = _cookie_token(await _login(client))
        response = await client.post(
            "/api/auth/refresh",
            headers={"Cookie": f"{COOKIE}={token}", "Origin": "https://evil.example"},
        )
    assert response.status_code == 403
    assert "set-cookie" not in response.headers


# --- POST /api/auth/logout ---


async def test_logout_revokes_the_token_for_the_next_request(migrated_db) -> None:
    await _seed(migrated_db)
    app, _settings = _make_app(migrated_db)
    async with _client(app) as client:
        token = _cookie_token(await _login(client))
        assert (await client.get(PROTECTED, headers=_headers(token))).status_code == 200
        assert (
            await client.post("/api/auth/logout", headers=_headers(token, origin=True))
        ).status_code == 200
        # The very next authenticated request with the same token is refused.
        revoked = await client.get(PROTECTED, headers=_headers(token))
    assert revoked.status_code == 401
    assert revoked.json()["error"]["code"] == "authentication_failed"


async def test_logout_twice_is_not_a_server_error(migrated_db) -> None:
    await _seed(migrated_db)
    app, _settings = _make_app(migrated_db)
    async with _client(app) as client:
        token = _cookie_token(await _login(client))
        first = await client.post("/api/auth/logout", headers=_headers(token, origin=True))
        second = await client.post("/api/auth/logout", headers=_headers(token, origin=True))
    assert first.status_code == 200
    assert second.status_code == 401  # already revoked: refused, never a 5xx


# --- Per-account login lockout ---


async def test_five_failed_logins_lock_the_account(migrated_db) -> None:
    await _seed(migrated_db)
    app, _settings = _make_app(migrated_db)
    async with _client(app) as client:
        for _ in range(5):
            failed = await _login(client, password="wrong-password")
            assert failed.status_code == 401
        locked = await _login(client)
        # The correct password is still refused while the lock holds.
        still_locked = await _login(client)
    assert locked.status_code == 429
    assert locked.json()["error"]["code"] == "rate_limited"
    assert int(locked.headers["Retry-After"]) >= 1
    assert still_locked.status_code == 429
    assert "set-cookie" not in still_locked.headers


async def test_successful_login_clears_the_failure_counter(migrated_db) -> None:
    await _seed(migrated_db)
    app, _settings = _make_app(migrated_db)
    async with _client(app) as client:
        for _ in range(4):
            assert (await _login(client, password="wrong-password")).status_code == 401
        assert (await _login(client)).status_code == 200
        # The counter restarted at the successful login: five fresh failures
        # are all counted (never a premature lock at the old total) and then
        # the account locks, which could only happen from a cleared counter.
        for _ in range(5):
            assert (await _login(client, password="wrong-password")).status_code == 401
        assert (await _login(client)).status_code == 429


async def test_lockout_is_indistinguishable_for_unknown_emails(migrated_db) -> None:
    await _seed(migrated_db)
    app, _settings = _make_app(migrated_db)
    async with _client(app) as client:
        for _ in range(5):
            await _login(client, password="wrong-password")
        known = await _login(client, password="wrong-password")
        for _ in range(5):
            await _login(client, email=GHOST_EMAIL, password="wrong-password")
        unknown = await _login(client, email=GHOST_EMAIL, password="wrong-password")
    assert known.status_code == unknown.status_code == 429
    assert known.json() == unknown.json()
    for response in (known, unknown):
        assert int(response.headers["Retry-After"]) >= 1
        assert EMAIL not in response.text and GHOST_EMAIL not in response.text
    # Same lock state, so the retry hint can only differ within clock resolution.
    assert abs(int(known.headers["Retry-After"]) - int(unknown.headers["Retry-After"])) <= 1


# --- Existing login and session behavior is preserved ---


async def test_login_still_issues_a_working_token_and_the_bucket_still_applies(
    migrated_db,
) -> None:
    await _seed(migrated_db)
    app, _settings = _make_app(migrated_db, rate_limit_requests=3, rate_limit_window_seconds=60)
    async with _client(app) as client:
        login = await _login(client)
        assert login.status_code == 200
        token = _cookie_token(login)
        assert (await client.get(PROTECTED, headers=_headers(token))).status_code == 200
        for _ in range(2):
            assert (await client.get(PROTECTED, headers=_headers(token))).status_code == 200
        limited = await client.get(PROTECTED, headers=_headers(token))
    assert limited.status_code == 429
    assert limited.json()["error"]["code"] == "rate_limited"
    assert int(limited.headers["Retry-After"]) >= 1
