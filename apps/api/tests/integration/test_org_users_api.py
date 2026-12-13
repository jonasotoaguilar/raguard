"""Integration tests: admin user provisioning (S2).

Runs against a real disposable PostgreSQL via ``migrated_db``. ``POST
/api/org/users`` creates a user plus a membership in the caller's tenant behind
``users.manage``, stores the same Argon2id hash login verifies, never returns
the hash, and answers 201/403/409/404/422 exactly as specified. The created
user can log in immediately and only ever sees the caller's tenant, and each
success records exactly one ``user.created`` audit row in the same transaction.
"""

import uuid

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from raguard_api.audit import AuditAction, AuditEvent
from raguard_api.auth.jwt import create_access_token
from raguard_api.auth.passwords import hash_password, verify_password
from raguard_api.auth.router import create_auth_router
from raguard_api.config import Settings, get_settings
from raguard_api.errors import register_error_handlers
from raguard_api.identity.models import Membership, Role, Tenant, User
from raguard_api.org.router import create_org_router
from sqlalchemy import select

pytestmark = pytest.mark.integration

JWT_SECRET = "test-secret-0123456789abcdef1234"
ORIGIN = "http://localhost:5173"
NEW_PASSWORD = "brand-new-password-1"
ALL_CAPABILITIES = [
    "org.settings.manage",
    "users.manage",
    "documents.manage",
    "corpus.view",
    "chat.use",
]
MEMBER_CAPABILITIES = ["corpus.view", "chat.use"]


def _make_app(db):
    settings = Settings(
        jwt_secret=JWT_SECRET,
        jwt_issuer="raguard-test",
        jwt_audience="raguard-api",
        allowed_origins=[ORIGIN],
    )
    app = FastAPI()
    register_error_handlers(app)
    app.include_router(create_org_router(session_factory=db.session_factory))
    app.include_router(create_auth_router(settings=settings, session_factory=db.session_factory))
    app.dependency_overrides[get_settings] = lambda: settings
    return app, settings


async def _seed(db):
    """Tenant A: admin (manage) + member. Tenant B: carol (manage) + own role."""
    async with db.session_factory() as session:
        admin = User(email="admin-a@example.com", password_hash=hash_password("admin-password-1"))
        member = User(email="member-a@example.com", password_hash=hash_password("member-pass-1"))
        carol = User(email="carol-b@example.com", password_hash="x")
        session.add_all([admin, member, carol])
        tenant_a = Tenant(name="Tenant A")
        tenant_b = Tenant(name="Tenant B")
        session.add_all([tenant_a, tenant_b])
        await session.flush()
        admin_role = Role(tenant_id=tenant_a.id, name="admin", capabilities=ALL_CAPABILITIES)
        member_role = Role(tenant_id=tenant_a.id, name="member", capabilities=MEMBER_CAPABILITIES)
        carol_role = Role(tenant_id=tenant_b.id, name="admin", capabilities=ALL_CAPABILITIES)
        session.add_all([admin_role, member_role, carol_role])
        await session.flush()
        session.add_all(
            [
                Membership(tenant_id=tenant_a.id, user_id=admin.id, role_id=admin_role.id),
                Membership(tenant_id=tenant_a.id, user_id=member.id, role_id=member_role.id),
                Membership(tenant_id=tenant_b.id, user_id=carol.id, role_id=carol_role.id),
            ]
        )
        await session.commit()
        return {
            "tenant_a": tenant_a.id,
            "tenant_b": tenant_b.id,
            "admin": admin.id,
            "member": member.id,
            "carol": carol.id,
            "admin_role": admin_role.id,
            "member_role": member_role.id,
            "carol_role": carol_role.id,
        }


def _client(app):
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver")


def _cookie(token: str) -> dict[str, str]:
    return {"Cookie": f"raguard_session={token}"}


def _admin_headers(settings, ids) -> dict[str, str]:
    token = create_access_token(user_id=ids["admin"], tenant_id=ids["tenant_a"], settings=settings)
    return _cookie(token)


async def _membership_of(db, user_id: uuid.UUID) -> Membership | None:
    async with db.session_factory() as session:
        return (
            await session.execute(select(Membership).where(Membership.user_id == user_id))
        ).scalar_one_or_none()


async def _user_by_email(db, email: str) -> User | None:
    async with db.session_factory() as session:
        return (await session.execute(select(User).where(User.email == email))).scalar_one_or_none()


async def _audit_events(db) -> list[AuditEvent]:
    async with db.session_factory() as session:
        return list((await session.execute(select(AuditEvent))).scalars().all())


async def test_admin_creates_user_with_membership_and_audit_row(migrated_db):
    ids = await _seed(migrated_db)
    app, settings = _make_app(migrated_db)
    async with _client(app) as client:
        response = await client.post(
            "/api/org/users",
            json={
                "email": "  New.User@Example.COM ",
                "password": NEW_PASSWORD,
                "role_id": str(ids["member_role"]),
            },
            headers=_admin_headers(settings, ids),
        )
    assert response.status_code == 201
    body = response.json()
    assert set(body) == {"id", "email"}
    assert body["email"] == "new.user@example.com"
    assert "password" not in response.text.lower()
    assert "argon2" not in response.text.lower()

    user = await _user_by_email(migrated_db, "new.user@example.com")
    assert str(user.id) == body["id"]
    assert user.password_hash != NEW_PASSWORD
    assert verify_password(NEW_PASSWORD, user.password_hash)  # same hasher as login
    membership = await _membership_of(migrated_db, user.id)
    assert membership.tenant_id == ids["tenant_a"]
    assert membership.role_id == ids["member_role"]
    assert membership.user_id == user.id

    events = await _audit_events(migrated_db)
    assert len(events) == 1
    event = events[0]
    assert event.action == AuditAction.user_created.value
    assert event.tenant_id == ids["tenant_a"]
    assert event.actor_user_id == ids["admin"]
    assert event.target_type == "user"
    assert event.target_id == body["id"]


async def test_created_user_can_log_in_and_sees_only_the_callers_tenant(migrated_db):
    ids = await _seed(migrated_db)
    app, settings = _make_app(migrated_db)
    async with _client(app) as client:
        created = await client.post(
            "/api/org/users",
            json={
                "email": "fresh@example.com",
                "password": NEW_PASSWORD,
                "role_id": str(ids["admin_role"]),
            },
            headers=_admin_headers(settings, ids),
        )
        assert created.status_code == 201
        login = await client.post(
            "/api/auth/login",
            json={"email": "fresh@example.com", "password": NEW_PASSWORD},
            headers={"Origin": ORIGIN},
        )
        assert login.status_code == 200
        token = login.headers["set-cookie"].split(";", 1)[0].split("=", 1)[1]
        users = await client.get("/api/org/users", headers=_cookie(token))

    assert users.status_code == 200
    emails = {user["email"] for user in users.json()["users"]}
    assert emails == {"admin-a@example.com", "member-a@example.com", "fresh@example.com"}
    assert "carol-b@example.com" not in users.text


async def test_create_user_without_users_manage_is_403(migrated_db):
    ids = await _seed(migrated_db)
    app, settings = _make_app(migrated_db)
    token = create_access_token(user_id=ids["member"], tenant_id=ids["tenant_a"], settings=settings)
    async with _client(app) as client:
        response = await client.post(
            "/api/org/users",
            json={
                "email": "escalated@example.com",
                "password": NEW_PASSWORD,
                "role_id": str(ids["admin_role"]),
            },
            headers=_cookie(token),
        )
    assert response.status_code == 403
    assert response.json() == {
        "error": {"code": "forbidden", "message": "Insufficient permissions"}
    }
    assert await _user_by_email(migrated_db, "escalated@example.com") is None
    assert await _audit_events(migrated_db) == []


async def test_duplicate_email_is_409_with_the_specified_message(migrated_db):
    ids = await _seed(migrated_db)
    app, settings = _make_app(migrated_db)
    async with _client(app) as client:
        response = await client.post(
            "/api/org/users",
            json={
                "email": "MEMBER-A@example.com",  # canonicalizes onto the seeded address
                "password": NEW_PASSWORD,
                "role_id": str(ids["member_role"]),
            },
            headers=_admin_headers(settings, ids),
        )
    assert response.status_code == 409
    assert response.json() == {"error": {"code": "conflict", "message": "email already registered"}}
    assert await _audit_events(migrated_db) == []


async def test_unknown_or_foreign_role_is_404(migrated_db):
    ids = await _seed(migrated_db)
    app, settings = _make_app(migrated_db)
    async with _client(app) as client:
        unknown = await client.post(
            "/api/org/users",
            json={
                "email": "unknown-role@example.com",
                "password": NEW_PASSWORD,
                "role_id": str(uuid.uuid4()),
            },
            headers=_admin_headers(settings, ids),
        )
        foreign = await client.post(
            "/api/org/users",
            json={
                "email": "foreign-role@example.com",
                "password": NEW_PASSWORD,
                "role_id": str(ids["carol_role"]),
            },
            headers=_admin_headers(settings, ids),
        )
    for response in (unknown, foreign):
        assert response.status_code == 404
        assert response.json() == {"error": {"code": "not_found", "message": "Role not found"}}
    assert await _user_by_email(migrated_db, "unknown-role@example.com") is None
    assert await _user_by_email(migrated_db, "foreign-role@example.com") is None
    assert await _audit_events(migrated_db) == []


@pytest.mark.parametrize(
    "payload",
    [
        {"email": "not-an-email", "password": NEW_PASSWORD, "role_id": "role"},
        {"email": "short-password@example.com", "password": "too-short", "role_id": "role"},
        {"email": "bad-role@example.com", "password": NEW_PASSWORD, "role_id": "not-a-uuid"},
        {"email": "", "password": NEW_PASSWORD, "role_id": "role"},
        {},
    ],
)
async def test_malformed_payload_is_422(migrated_db, payload):
    ids = await _seed(migrated_db)
    app, settings = _make_app(migrated_db)
    body = {**payload}
    if body.get("role_id") == "role":
        body["role_id"] = str(ids["member_role"])
    async with _client(app) as client:
        response = await client.post(
            "/api/org/users", json=body, headers=_admin_headers(settings, ids)
        )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_request"
    assert await _audit_events(migrated_db) == []


async def test_provisioning_leaves_existing_admin_routes_intact(migrated_db):
    """PRESERVE: user listing and role capability updates keep their contracts."""
    ids = await _seed(migrated_db)
    app, settings = _make_app(migrated_db)
    headers = _admin_headers(settings, ids)
    async with _client(app) as client:
        listed = await client.get("/api/org/users", headers=headers)
        role = await client.patch(
            f"/api/org/roles/{ids['member_role']}",
            json={"capabilities": ["corpus.view"]},
            headers=headers,
        )
    assert listed.status_code == 200
    assert {user["email"] for user in listed.json()["users"]} == {
        "admin-a@example.com",
        "member-a@example.com",
    }
    assert role.status_code == 200
    assert role.json()["capabilities"] == ["corpus.view"]
