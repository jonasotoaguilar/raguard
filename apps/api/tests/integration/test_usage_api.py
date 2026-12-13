"""Integration tests: per-tenant usage metering (S11).

Runs against a real disposable PostgreSQL via ``migrated_db``. Every completed
chat completion records exactly one ``usage_events`` row carrying the token
counts the provider adapter reported, a provider response without usage data
records zeros and still answers, and ``GET /api/org/usage`` aggregates only the
caller's tenant over the ``days`` window behind ``org.settings.manage``. The
metering leaves the pre-existing chat response contract intact.
"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from raguard_api.auth.jwt import create_access_token
from raguard_api.chat.contracts import Completion, CompletionUsage, FakeCompleter
from raguard_api.chat.router import create_chat_router
from raguard_api.config import Settings, get_settings
from raguard_api.documents.contracts import FakeEmbedder
from raguard_api.documents.models import Chunk, Document
from raguard_api.errors import register_error_handlers
from raguard_api.identity.models import Membership, Role, Tenant, User
from raguard_api.org.router import create_org_router
from raguard_api.usage import UsageEvent, UsageKind
from sqlalchemy import select

pytestmark = pytest.mark.integration

JWT_SECRET = "test-secret-0123456789abcdef1234"

ADMIN_CAPABILITIES = [
    "org.settings.manage",
    "users.manage",
    "documents.manage",
    "corpus.view",
    "chat.use",
]
MEMBER_CAPABILITIES = ["corpus.view", "chat.use"]

MODEL = "gpt-4o-mini"
PROMPT_TOKENS = 1234
COMPLETION_TOKENS = 56
ANSWER_TEXT = "Alpha sources say [1]."


class _UsageCompleter:
    """Completer that reports the provider's token usage with its answer."""

    def __init__(self, text: str = ANSWER_TEXT, *, usage: CompletionUsage | None = None) -> None:
        self.text = text
        self.usage = usage
        self.calls: list[object] = []

    def complete(self, prompt):
        self.calls.append(prompt)
        return Completion(self.text, usage=self.usage)


def _make_app(db, *, completer=None) -> tuple[FastAPI, Settings]:
    settings = Settings(
        jwt_secret=JWT_SECRET, jwt_issuer="raguard-test", jwt_audience="raguard-api"
    )
    app = FastAPI()
    register_error_handlers(app)
    app.include_router(create_org_router(session_factory=db.session_factory))
    app.include_router(
        create_chat_router(
            session_factory=db.session_factory,
            settings=settings,
            embedder=FakeEmbedder(),
            completer=completer if completer is not None else FakeCompleter(ANSWER_TEXT),
        )
    )
    app.dependency_overrides[get_settings] = lambda: settings
    return app, settings


async def _seed(db):
    """Tenant A with an admin (all capabilities), a member, and one chunk.

    Tenant B has its own admin so tenant isolation of the usage read is
    observable: only the caller's rows may ever be aggregated.
    """
    embedder = FakeEmbedder()
    async with db.session_factory() as session:
        admin = User(email="admin-a@example.com", password_hash="x")
        member = User(email="member-a@example.com", password_hash="x")
        foreign = User(email="admin-b@example.com", password_hash="x")
        tenant_a = Tenant(name="Tenant A")
        tenant_b = Tenant(name="Tenant B")
        session.add_all([admin, member, foreign, tenant_a, tenant_b])
        await session.flush()
        admin_role = Role(tenant_id=tenant_a.id, name="admin", capabilities=ADMIN_CAPABILITIES)
        member_role = Role(tenant_id=tenant_a.id, name="member", capabilities=MEMBER_CAPABILITIES)
        foreign_role = Role(tenant_id=tenant_b.id, name="admin", capabilities=ADMIN_CAPABILITIES)
        doc = Document(
            tenant_id=tenant_a.id,
            name="alpha-guide.pdf",
            storage_key=f"{tenant_a.id}/doc-a/alpha-guide.pdf",
        )
        session.add_all([admin_role, member_role, foreign_role, doc])
        await session.flush()
        chunk = Chunk(
            tenant_id=tenant_a.id,
            document_id=doc.id,
            position=0,
            content="alpha beta gamma",
            embedding=embedder.embed(["alpha beta gamma"])[0],
        )
        session.add(chunk)
        session.add_all(
            [
                Membership(tenant_id=tenant_a.id, user_id=admin.id, role_id=admin_role.id),
                Membership(tenant_id=tenant_a.id, user_id=member.id, role_id=member_role.id),
                Membership(tenant_id=tenant_b.id, user_id=foreign.id, role_id=foreign_role.id),
            ]
        )
        await session.commit()
        return {
            "tenant_a": tenant_a.id,
            "tenant_b": tenant_b.id,
            "admin": admin.id,
            "member": member.id,
            "foreign": foreign.id,
            "doc": doc.id,
            "chunk": chunk.id,
        }


def _client(app) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver")


def _headers(settings: Settings, *, user_id: uuid.UUID, tenant_id: uuid.UUID) -> dict[str, str]:
    token = create_access_token(user_id=user_id, tenant_id=tenant_id, settings=settings)
    return {"Cookie": f"raguard_session={token}"}


def _admin_headers(settings, ids) -> dict[str, str]:
    return _headers(settings, user_id=ids["admin"], tenant_id=ids["tenant_a"])


async def _usage_events(db) -> list[UsageEvent]:
    async with db.session_factory() as session:
        return list(
            (
                await session.execute(
                    select(UsageEvent).order_by(UsageEvent.created_at.asc(), UsageEvent.id.asc())
                )
            )
            .scalars()
            .all()
        )


async def _insert_event(
    db, *, tenant_id: uuid.UUID, created_at: datetime, prompt_tokens: int, completion_tokens: int
) -> None:
    async with db.session_factory() as session:
        session.add(
            UsageEvent(
                tenant_id=tenant_id,
                kind=UsageKind.chat_completion.value,
                model=MODEL,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                created_at=created_at,
            )
        )
        await session.commit()


async def test_chat_completion_records_the_provider_token_counts(migrated_db):
    ids = await _seed(migrated_db)
    completer = _UsageCompleter(
        usage=CompletionUsage(
            model=MODEL, prompt_tokens=PROMPT_TOKENS, completion_tokens=COMPLETION_TOKENS
        )
    )
    app, settings = _make_app(migrated_db, completer=completer)
    async with _client(app) as client:
        response = await client.post(
            "/api/chat", json={"query": "alpha"}, headers=_admin_headers(settings, ids)
        )

    assert response.status_code == 200
    assert set(response.json()) == {"answer", "citations"}
    assert response.json()["answer"] == ANSWER_TEXT

    events = await _usage_events(migrated_db)
    assert len(events) == 1
    event = events[0]
    assert event.tenant_id == ids["tenant_a"]
    assert event.kind == UsageKind.chat_completion.value
    assert event.model == MODEL
    assert event.prompt_tokens == PROMPT_TOKENS
    assert event.completion_tokens == COMPLETION_TOKENS


async def test_completion_without_usage_records_zeros_and_still_answers(migrated_db):
    ids = await _seed(migrated_db)
    app, settings = _make_app(migrated_db, completer=FakeCompleter(ANSWER_TEXT))
    async with _client(app) as client:
        response = await client.post(
            "/api/chat", json={"query": "alpha"}, headers=_admin_headers(settings, ids)
        )

    assert response.status_code == 200
    assert response.json()["answer"] == ANSWER_TEXT
    assert len(response.json()["citations"]) == 1

    events = await _usage_events(migrated_db)
    assert len(events) == 1
    assert events[0].tenant_id == ids["tenant_a"]
    assert events[0].tenant_id != ids["tenant_b"]
    assert events[0].kind == UsageKind.chat_completion.value
    assert events[0].model is None
    assert events[0].prompt_tokens == 0
    assert events[0].completion_tokens == 0


async def test_usage_endpoint_aggregates_only_the_callers_tenant(migrated_db):
    ids = await _seed(migrated_db)
    now = datetime.now(UTC)
    await _insert_event(
        migrated_db,
        tenant_id=ids["tenant_a"],
        created_at=now - timedelta(days=1),
        prompt_tokens=100,
        completion_tokens=10,
    )
    await _insert_event(
        migrated_db,
        tenant_id=ids["tenant_a"],
        created_at=now - timedelta(days=2),
        prompt_tokens=200,
        completion_tokens=20,
    )
    await _insert_event(
        migrated_db,
        tenant_id=ids["tenant_b"],
        created_at=now - timedelta(days=1),
        prompt_tokens=999,
        completion_tokens=99,
    )
    app, settings = _make_app(migrated_db)
    async with _client(app) as client:
        response = await client.get("/api/org/usage", headers=_admin_headers(settings, ids))

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"since", "chat_completion"}
    assert body["chat_completion"] == {
        "requests": 2,
        "prompt_tokens": 300,
        "completion_tokens": 30,
    }
    since = datetime.fromisoformat(body["since"])
    assert abs((now - timedelta(days=30) - since).total_seconds()) < 60


async def test_usage_endpoint_respects_the_days_window(migrated_db):
    ids = await _seed(migrated_db)
    now = datetime.now(UTC)
    await _insert_event(
        migrated_db,
        tenant_id=ids["tenant_a"],
        created_at=now - timedelta(days=1),
        prompt_tokens=10,
        completion_tokens=1,
    )
    await _insert_event(
        migrated_db,
        tenant_id=ids["tenant_a"],
        created_at=now - timedelta(days=40),
        prompt_tokens=20,
        completion_tokens=2,
    )
    app, settings = _make_app(migrated_db)
    async with _client(app) as client:
        default_window = await client.get("/api/org/usage", headers=_admin_headers(settings, ids))
        wide_window = await client.get(
            "/api/org/usage?days=60", headers=_admin_headers(settings, ids)
        )

    assert default_window.status_code == 200
    assert default_window.json()["chat_completion"] == {
        "requests": 1,
        "prompt_tokens": 10,
        "completion_tokens": 1,
    }
    assert wide_window.status_code == 200
    assert wide_window.json()["chat_completion"] == {
        "requests": 2,
        "prompt_tokens": 30,
        "completion_tokens": 3,
    }
    since = datetime.fromisoformat(wide_window.json()["since"])
    assert abs((now - timedelta(days=60) - since).total_seconds()) < 60


async def test_usage_endpoint_returns_zeros_for_a_tenant_without_events(migrated_db):
    ids = await _seed(migrated_db)
    app, settings = _make_app(migrated_db)
    async with _client(app) as client:
        response = await client.get("/api/org/usage", headers=_admin_headers(settings, ids))

    assert response.status_code == 200
    body = response.json()
    assert body["chat_completion"] == {
        "requests": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
    }
    assert datetime.fromisoformat(body["since"]) <= datetime.now(UTC)


async def test_usage_endpoint_requires_the_org_settings_capability(migrated_db):
    ids = await _seed(migrated_db)
    app, settings = _make_app(migrated_db)
    async with _client(app) as client:
        response = await client.get(
            "/api/org/usage",
            headers=_headers(settings, user_id=ids["member"], tenant_id=ids["tenant_a"]),
        )

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "forbidden"


@pytest.mark.parametrize("days", [0, -1, 366, 10_000])
async def test_usage_endpoint_rejects_an_out_of_bounds_days_window(migrated_db, days):
    ids = await _seed(migrated_db)
    app, settings = _make_app(migrated_db)
    async with _client(app) as client:
        response = await client.get(
            f"/api/org/usage?days={days}", headers=_admin_headers(settings, ids)
        )

    assert response.status_code == 422
    body = response.json()
    assert body["error"]["code"] == "invalid_request"
    assert body["error"]["message"] == "days must be between 1 and 365"


async def test_grounded_answer_and_citations_are_unchanged_by_metering(migrated_db):
    ids = await _seed(migrated_db)
    metered_app, settings = _make_app(
        migrated_db,
        completer=_UsageCompleter(
            usage=CompletionUsage(
                model=MODEL, prompt_tokens=PROMPT_TOKENS, completion_tokens=COMPLETION_TOKENS
            )
        ),
    )
    metered_app_no_usage, _ = _make_app(migrated_db, completer=FakeCompleter(ANSWER_TEXT))
    async with _client(metered_app) as client:
        metered = await client.post(
            "/api/chat", json={"query": "alpha"}, headers=_admin_headers(settings, ids)
        )
    async with _client(metered_app_no_usage) as client:
        without_usage = await client.post(
            "/api/chat", json={"query": "alpha"}, headers=_admin_headers(settings, ids)
        )

    assert metered.status_code == 200
    assert metered.json() == without_usage.json()
    body = metered.json()
    assert body["answer"] == ANSWER_TEXT
    assert len(body["citations"]) == 1
    citation = body["citations"][0]
    assert set(citation) == {"chunk_id", "document_id", "document_name", "position", "content"}
    assert citation["content"] == "alpha beta gamma"
    assert citation["document_name"] == "alpha-guide.pdf"
    assert citation["position"] == 0
    assert uuid.UUID(citation["chunk_id"]) == ids["chunk"]
    assert uuid.UUID(citation["document_id"]) == ids["doc"]
    # Both completions were metered: one row each, the second with zeros.
    events = await _usage_events(migrated_db)
    assert len(events) == 2
