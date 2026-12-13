"""Integration tests: append-only audit trail of privileged actions (S1).

Runs against a real disposable PostgreSQL via ``migrated_db``. Every listed
privileged mutation writes exactly one row inside its own transaction (failed
or rolled-back mutations leave none), ``GET /api/org/audit`` is tenant-scoped
and newest-first behind ``org.settings.manage``, and the audit wiring leaves
the pre-existing route contracts intact.
"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from raguard_api.audit import AuditAction, AuditEvent, record_audit_event
from raguard_api.auth.jwt import create_access_token
from raguard_api.auth.passwords import hash_password
from raguard_api.auth.router import create_auth_router
from raguard_api.config import Settings, get_settings
from raguard_api.documents.contracts import FakeJobQueue, FakeObjectStore
from raguard_api.documents.models import Document, DocumentGrant
from raguard_api.documents.router import create_documents_router
from raguard_api.errors import register_error_handlers
from raguard_api.identity.models import Membership, Role, Tenant, User
from raguard_api.org.router import create_org_router
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

pytestmark = pytest.mark.integration

JWT_SECRET = "test-secret-0123456789abcdef1234"
ORIGIN = "http://localhost:5173"
PASSWORD = "s3cret-password-123"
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
    app.include_router(
        create_documents_router(
            session_factory=db.session_factory,
            settings=settings,
            store=FakeObjectStore(),
            queue=FakeJobQueue(),
        )
    )
    app.dependency_overrides[get_settings] = lambda: settings
    return app, settings


async def _seed(db):
    """Tenant A: admin + member with a tenant document. Tenant B: carol + document."""
    async with db.session_factory() as session:
        admin = User(email="admin-a@example.com", password_hash=hash_password(PASSWORD))
        member = User(email="member-a@example.com", password_hash="x")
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
        admin_membership = Membership(
            tenant_id=tenant_a.id, user_id=admin.id, role_id=admin_role.id
        )
        member_membership = Membership(
            tenant_id=tenant_a.id, user_id=member.id, role_id=member_role.id
        )
        session.add_all(
            [
                admin_membership,
                member_membership,
                Membership(tenant_id=tenant_b.id, user_id=carol.id, role_id=carol_role.id),
            ]
        )
        doc_a = Document(
            tenant_id=tenant_a.id,
            name="a.pdf",
            status="indexed",
            storage_key=f"{tenant_a.id}/a/a.pdf",
            dispatch_ready=True,
        )
        doc_b = Document(
            tenant_id=tenant_b.id,
            name="b.pdf",
            status="indexed",
            storage_key=f"{tenant_b.id}/b/b.pdf",
            dispatch_ready=True,
        )
        session.add_all([doc_a, doc_b])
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
            "admin_membership": admin_membership.id,
            "member_membership": member_membership.id,
            "doc_a": doc_a.id,
            "doc_b": doc_b.id,
        }


def _client(app):
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver")


def _cookie(token: str) -> dict[str, str]:
    return {"Cookie": f"raguard_session={token}"}


def _token(settings: Settings, *, user_id: uuid.UUID, tenant_id: uuid.UUID) -> str:
    return create_access_token(user_id=user_id, tenant_id=tenant_id, settings=settings)


def _admin_headers(settings, ids) -> dict[str, str]:
    return _cookie(_token(settings, user_id=ids["admin"], tenant_id=ids["tenant_a"]))


async def _audit_events(db) -> list[AuditEvent]:
    async with db.session_factory() as session:
        return list(
            (
                await session.execute(
                    select(AuditEvent).order_by(AuditEvent.created_at.asc(), AuditEvent.id.asc())
                )
            )
            .scalars()
            .all()
        )


async def test_capability_update_records_one_audit_row(migrated_db):
    ids = await _seed(migrated_db)
    app, settings = _make_app(migrated_db)
    async with _client(app) as client:
        response = await client.patch(
            f"/api/org/roles/{ids['member_role']}",
            json={"capabilities": ["corpus.view"]},
            headers=_admin_headers(settings, ids),
        )
    assert response.status_code == 200

    events = await _audit_events(migrated_db)
    assert len(events) == 1
    event = events[0]
    assert event.tenant_id == ids["tenant_a"]
    assert event.actor_user_id == ids["admin"]
    assert event.action == AuditAction.user_capabilities_updated.value
    assert event.target_type == "role"
    assert event.target_id == str(ids["member_role"])
    assert event.event_metadata == {}


async def test_membership_role_change_records_one_audit_row(migrated_db):
    ids = await _seed(migrated_db)
    app, settings = _make_app(migrated_db)
    async with _client(app) as client:
        response = await client.patch(
            f"/api/org/memberships/{ids['admin_membership']}",
            json={"role_id": str(ids["member_role"])},
            headers=_admin_headers(settings, ids),
        )
    assert response.status_code == 200

    events = await _audit_events(migrated_db)
    assert len(events) == 1
    assert events[0].action == AuditAction.membership_role_updated.value
    assert events[0].actor_user_id == ids["admin"]
    assert events[0].target_type == "membership"
    assert events[0].target_id == str(ids["admin_membership"])
    assert events[0].tenant_id == ids["tenant_a"]


async def test_visibility_change_records_one_audit_row(migrated_db):
    ids = await _seed(migrated_db)
    app, settings = _make_app(migrated_db)
    async with _client(app) as client:
        response = await client.patch(
            f"/api/documents/{ids['doc_a']}/visibility",
            json={"visibility": "restricted"},
            headers=_admin_headers(settings, ids),
        )
    assert response.status_code == 200

    events = await _audit_events(migrated_db)
    assert len(events) == 1
    assert events[0].action == AuditAction.document_visibility_updated.value
    assert events[0].target_type == "document"
    assert events[0].target_id == str(ids["doc_a"])


async def test_grant_create_and_delete_record_one_row_each(migrated_db):
    ids = await _seed(migrated_db)
    app, settings = _make_app(migrated_db)
    headers = _admin_headers(settings, ids)
    async with _client(app) as client:
        created = await client.post(
            f"/api/documents/{ids['doc_a']}/grants",
            json={"grantee_type": "user", "grantee_id": str(ids["member"])},
            headers=headers,
        )
        assert created.status_code == 201
        grant_id = created.json()["id"]
        deleted = await client.delete(
            f"/api/documents/{ids['doc_a']}/grants/{grant_id}", headers=headers
        )
    assert deleted.status_code == 204

    events = await _audit_events(migrated_db)
    assert [event.action for event in events] == [
        AuditAction.document_grant_created.value,
        AuditAction.document_grant_deleted.value,
    ]
    assert [event.target_type for event in events] == ["document_grant", "document_grant"]
    assert [event.target_id for event in events] == [grant_id, grant_id]


async def test_document_delete_records_one_audit_row(migrated_db):
    ids = await _seed(migrated_db)
    app, settings = _make_app(migrated_db)
    async with _client(app) as client:
        response = await client.delete(
            f"/api/documents/{ids['doc_a']}", headers=_admin_headers(settings, ids)
        )
    assert response.status_code == 204

    events = await _audit_events(migrated_db)
    assert len(events) == 1
    assert events[0].action == AuditAction.document_deleted.value
    assert events[0].target_type == "document"
    assert events[0].target_id == str(ids["doc_a"])
    assert events[0].actor_user_id == ids["admin"]


async def test_successful_login_records_one_audit_row(migrated_db):
    ids = await _seed(migrated_db)
    app, _ = _make_app(migrated_db)
    async with _client(app) as client:
        response = await client.post(
            "/api/auth/login",
            json={"email": "admin-a@example.com", "password": PASSWORD},
            headers={"Origin": ORIGIN},
        )
    assert response.status_code == 200

    events = await _audit_events(migrated_db)
    assert len(events) == 1
    event = events[0]
    assert event.action == AuditAction.auth_login_succeeded.value
    assert event.actor_user_id == ids["admin"]
    assert event.tenant_id == ids["tenant_a"]
    assert event.target_id is None
    assert PASSWORD not in str(event.event_metadata)
    assert "password" not in str(event.event_metadata).lower()


async def test_rejected_mutations_record_no_audit_row(migrated_db):
    ids = await _seed(migrated_db)
    app, settings = _make_app(migrated_db)
    headers = _admin_headers(settings, ids)
    carol_headers = _cookie(_token(settings, user_id=ids["carol"], tenant_id=ids["tenant_b"]))
    async with _client(app) as client:
        invalid_capability = await client.patch(
            f"/api/org/roles/{ids['member_role']}",
            json={"capabilities": ["delete.everything"]},
            headers=headers,
        )
        cross_tenant_delete = await client.delete(
            f"/api/documents/{ids['doc_a']}", headers=carol_headers
        )
        duplicate_grant = await client.post(
            f"/api/documents/{ids['doc_a']}/grants",
            json={"grantee_type": "user", "grantee_id": str(uuid.uuid4())},
            headers=headers,
        )
        unknown_login = await client.post(
            "/api/auth/login",
            json={"email": "admin-a@example.com", "password": "wrong-password"},
            headers={"Origin": ORIGIN},
        )
    assert invalid_capability.status_code == 400
    assert cross_tenant_delete.status_code == 404
    assert duplicate_grant.status_code == 404  # unknown grantee is a neutral 404
    assert unknown_login.status_code == 401

    assert await _audit_events(migrated_db) == []


async def test_rolled_back_mutation_leaves_no_audit_row(migrated_db):
    """A mutation and its audit row share one transaction: rollback keeps neither."""
    ids = await _seed(migrated_db)
    async with migrated_db.session_factory() as session:
        document = await session.get(Document, ids["doc_a"])
        document.visibility = "restricted"
        await record_audit_event(
            session,
            tenant_id=ids["tenant_a"],
            actor_user_id=ids["admin"],
            action=AuditAction.document_visibility_updated,
            target_type="document",
            target_id=ids["doc_a"],
        )
        await session.rollback()

    async with migrated_db.session_factory() as session:
        document = await session.get(Document, ids["doc_a"])
        assert document.visibility == "tenant"
    assert await _audit_events(migrated_db) == []


async def test_audit_list_is_tenant_scoped_and_newest_first(migrated_db):
    ids = await _seed(migrated_db)
    now = datetime.now(UTC)
    async with migrated_db.session_factory() as session:
        session.add_all(
            [
                AuditEvent(
                    tenant_id=ids["tenant_a"],
                    actor_user_id=ids["admin"],
                    action=AuditAction.document_deleted.value,
                    target_type="document",
                    created_at=now - timedelta(minutes=2),
                ),
                AuditEvent(
                    tenant_id=ids["tenant_b"],
                    actor_user_id=ids["carol"],
                    action=AuditAction.document_grant_created.value,
                    target_type="document_grant",
                    target_id=str(uuid.uuid4()),
                    created_at=now - timedelta(minutes=1),
                ),
                AuditEvent(
                    tenant_id=ids["tenant_a"],
                    actor_user_id=ids["member"],
                    action=AuditAction.auth_login_succeeded.value,
                    target_type="session",
                    created_at=now,
                ),
            ]
        )
        await session.commit()

    app, settings = _make_app(migrated_db)
    async with _client(app) as client:
        response = await client.get("/api/org/audit", headers=_admin_headers(settings, ids))
    assert response.status_code == 200
    actions = [event["action"] for event in response.json()["events"]]
    assert actions == [
        AuditAction.auth_login_succeeded.value,
        AuditAction.document_deleted.value,
    ]
    assert ids["tenant_b"].hex not in response.text
    assert str(ids["carol"]) not in response.text


async def test_audit_list_requires_org_settings_manage(migrated_db):
    ids = await _seed(migrated_db)
    app, settings = _make_app(migrated_db)
    member_token = _token(settings, user_id=ids["member"], tenant_id=ids["tenant_a"])
    async with _client(app) as client:
        denied = await client.get("/api/org/audit", headers=_cookie(member_token))
        anonymous = await client.get("/api/org/audit")
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "forbidden"
    assert anonymous.status_code == 401


async def test_audit_list_defaults_bounds_and_item_shape(migrated_db):
    ids = await _seed(migrated_db)
    async with migrated_db.session_factory() as session:
        session.add_all(
            [
                AuditEvent(
                    tenant_id=ids["tenant_a"],
                    actor_user_id=ids["admin"],
                    action=AuditAction.document_deleted.value,
                    target_type="document",
                    target_id=str(uuid.uuid4()),
                    event_metadata={"source": "test"},
                )
                for _ in range(3)
            ]
        )
        await session.commit()

    app, settings = _make_app(migrated_db)
    headers = _admin_headers(settings, ids)
    async with _client(app) as client:
        default = await client.get("/api/org/audit", headers=headers)
        limited = await client.get("/api/org/audit?limit=2", headers=headers)
        minimum = await client.get("/api/org/audit?limit=1", headers=headers)
        maximum = await client.get("/api/org/audit?limit=200", headers=headers)
        below = await client.get("/api/org/audit?limit=0", headers=headers)
        above = await client.get("/api/org/audit?limit=201", headers=headers)

    assert default.status_code == 200
    assert len(default.json()["events"]) == 3
    assert len(limited.json()["events"]) == 2
    assert len(minimum.json()["events"]) == 1
    assert maximum.status_code == 200
    assert set(default.json()["events"][0]) == {
        "id",
        "action",
        "actor_user_id",
        "target_type",
        "target_id",
        "metadata",
        "created_at",
    }
    assert default.json()["events"][0]["metadata"] == {"source": "test"}
    for response in (below, above):
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "invalid_request"


async def test_audit_wiring_leaves_existing_route_contracts_intact(migrated_db):
    """PRESERVE: the touched routes keep their previous status codes and bodies."""
    ids = await _seed(migrated_db)
    app, settings = _make_app(migrated_db)
    headers = _admin_headers(settings, ids)
    async with _client(app) as client:
        role = await client.patch(
            f"/api/org/roles/{ids['member_role']}",
            json={"capabilities": ["corpus.view", "chat.use"]},
            headers=headers,
        )
        membership = await client.patch(
            f"/api/org/memberships/{ids['member_membership']}",
            json={"role_id": str(ids["admin_role"])},
            headers=headers,
        )
        document = await client.get(f"/api/documents/{ids['doc_a']}", headers=headers)
        deleted = await client.delete(f"/api/documents/{ids['doc_a']}", headers=headers)
        login = await client.post(
            "/api/auth/login",
            json={"email": "admin-a@example.com", "password": PASSWORD},
            headers={"Origin": ORIGIN},
        )

    assert role.status_code == 200
    assert role.json() == {
        "id": str(ids["member_role"]),
        "name": "member",
        "capabilities": ["corpus.view", "chat.use"],
    }
    assert membership.status_code == 200
    assert membership.json() == {
        "id": str(ids["member_membership"]),
        "role_id": str(ids["admin_role"]),
    }
    assert document.status_code == 200
    assert document.json() == {
        "id": str(ids["doc_a"]),
        "name": "a.pdf",
        "status": "indexed",
        "failure_reason": None,
        "visibility": "tenant",
    }
    assert deleted.status_code == 204
    assert deleted.content == b""
    assert login.status_code == 200
    assert login.json() == {"message": "ok"}
    assert login.headers["set-cookie"].startswith("raguard_session=")


async def test_grant_rows_are_untouched_by_audit_wiring(migrated_db):
    """PRESERVE: a created grant is still stored exactly once in its tenant."""
    ids = await _seed(migrated_db)
    app, settings = _make_app(migrated_db)
    async with _client(app) as client:
        created = await client.post(
            f"/api/documents/{ids['doc_a']}/grants",
            json={"grantee_type": "user", "grantee_id": str(ids["member"])},
            headers=_admin_headers(settings, ids),
        )
    assert created.status_code == 201
    async with migrated_db.session_factory() as session:
        grants = (
            (
                await session.execute(
                    select(DocumentGrant).where(DocumentGrant.document_id == ids["doc_a"])
                )
            )
            .scalars()
            .all()
        )
    assert [str(grant.id) for grant in grants] == [created.json()["id"]]


async def test_append_only_is_enforced_by_the_database(migrated_db):
    """S1: the database itself refuses UPDATE, DELETE and TRUNCATE.

    Without the trigger the trail is append-only only because no code path
    rewrites it; a direct statement would succeed. Every rejection must leave
    the stored rows untouched, and an INSERT must keep working.
    """
    tenant_id = uuid.uuid4()
    event_id = uuid.uuid4()
    async with migrated_db.engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO tenants (id, name) VALUES (:id, 'append-only-probe')"),
            {"id": tenant_id},
        )
        await conn.execute(
            text(
                "INSERT INTO audit_events (id, tenant_id, action, target_type) "
                "VALUES (:id, :tenant_id, 'document.deleted', 'document')"
            ),
            {"id": event_id, "tenant_id": tenant_id},
        )

    for statement in (
        "UPDATE audit_events SET action = 'user.created'",
        "DELETE FROM audit_events",
        "TRUNCATE audit_events",
        # Matches no row, yet must still be refused: the trigger is
        # statement-level, not per row.
        "UPDATE audit_events SET action = 'user.created' WHERE action = 'membership.role_updated'",
        "DELETE FROM audit_events WHERE action = 'membership.role_updated'",
    ):
        with pytest.raises(DBAPIError, match="audit_events is append-only"):
            async with migrated_db.engine.begin() as conn:
                await conn.execute(text(statement))

    async with migrated_db.engine.connect() as conn:
        rows = (
            (
                await conn.execute(
                    text("SELECT id, action FROM audit_events"),
                )
            )
            .mappings()
            .all()
        )
    assert [(row["id"], row["action"]) for row in rows] == [(event_id, "document.deleted")]

    second_id = uuid.uuid4()
    async with migrated_db.engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO audit_events (id, tenant_id, action, target_type) "
                "VALUES (:id, :tenant_id, 'user.created', 'user')"
            ),
            {"id": second_id, "tenant_id": tenant_id},
        )
        count = (
            await conn.execute(text("SELECT count(*) AS count FROM audit_events"))
        ).scalar_one()
    assert count == 2


async def test_usage_events_are_append_only_in_the_database(migrated_db):
    """S11: recorded usage rows cannot be rewritten or erased either.

    ``usage_events`` carries the same append-only promise as the audit trail, so
    the same guard covers it: any UPDATE, DELETE or TRUNCATE is refused by the
    database, and an INSERT keeps working.
    """
    tenant_id = uuid.uuid4()
    event_id = uuid.uuid4()
    async with migrated_db.engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO tenants (id, name) VALUES (:id, 'usage-append-only-probe')"),
            {"id": tenant_id},
        )
        await conn.execute(
            text(
                "INSERT INTO usage_events "
                "(id, tenant_id, kind, model, prompt_tokens, completion_tokens) "
                "VALUES (:id, :tenant_id, 'chat_completion', 'test-model', 7, 11)"
            ),
            {"id": event_id, "tenant_id": tenant_id},
        )

    for statement in (
        "UPDATE usage_events SET prompt_tokens = 0",
        "DELETE FROM usage_events",
        "TRUNCATE usage_events",
        # Matches no row, yet must still be refused: the trigger is
        # statement-level, not per row.
        "UPDATE usage_events SET prompt_tokens = 0 WHERE kind = 'embedding'",
        "DELETE FROM usage_events WHERE kind = 'embedding'",
    ):
        with pytest.raises(DBAPIError, match="usage_events is append-only"):
            async with migrated_db.engine.begin() as conn:
                await conn.execute(text(statement))

    async with migrated_db.engine.connect() as conn:
        rows = (
            (
                await conn.execute(
                    text("SELECT id, prompt_tokens, completion_tokens FROM usage_events"),
                )
            )
            .mappings()
            .all()
        )
    assert [dict(row) for row in rows] == [
        {"id": event_id, "prompt_tokens": 7, "completion_tokens": 11}
    ]

    async with migrated_db.engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO usage_events (id, tenant_id, kind, prompt_tokens, completion_tokens) "
                "VALUES (:id, :tenant_id, 'chat_completion', 0, 0)"
            ),
            {"id": uuid.uuid4(), "tenant_id": tenant_id},
        )
        count = (
            await conn.execute(text("SELECT count(*) AS count FROM usage_events"))
        ).scalar_one()
    assert count == 2
