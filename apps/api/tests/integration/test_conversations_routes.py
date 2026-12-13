"""Integration tests: bounded conversation list and message reads (S4, task T5).

``GET /api/conversations`` and the messages of ``GET /api/conversations/{id}``
accept optional ``limit`` (default 100, max 500) and ``offset`` (default 0);
non-numeric, negative, zero or above-max values answer 422 in the standard
envelope. The response bodies keep their existing envelope, ordering and row
shape, so a call without the new parameters is unchanged for a caller with fewer
rows than the default bound.
"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from raguard_api.auth.jwt import create_access_token
from raguard_api.chat.contracts import FakeCompleter
from raguard_api.chat.models import Conversation
from raguard_api.chat.router import create_chat_router, create_conversations_router
from raguard_api.config import Settings, get_settings
from raguard_api.documents.contracts import FakeEmbedder
from raguard_api.documents.models import Chunk, Document
from raguard_api.errors import register_error_handlers
from raguard_api.identity.models import Membership, Role, Tenant, User

pytestmark = pytest.mark.integration

JWT_SECRET = "test-secret-0123456789abcdef1234"
OUT_OF_RANGE_BOUNDS = (
    "limit=0",
    "limit=501",
    "offset=-1",
)

MALFORMED_BOUNDS = (
    "limit=abc",
    "limit=1.5",
    "offset=abc",
)


def _make_app(db):
    settings = Settings(
        jwt_secret=JWT_SECRET, jwt_issuer="raguard-test", jwt_audience="raguard-api"
    )
    app = FastAPI()
    register_error_handlers(app)
    app.include_router(
        create_chat_router(
            session_factory=db.session_factory,
            settings=settings,
            embedder=FakeEmbedder(),
            completer=FakeCompleter("Grounded [1]."),
        )
    )
    app.include_router(create_conversations_router(session_factory=db.session_factory))
    app.dependency_overrides[get_settings] = lambda: settings
    return app, settings


async def _seed(db):
    """Tenant A: one owner holding ``chat.use`` plus one retrievable document."""
    async with db.session_factory() as session:
        owner = User(email="owner-a@example.com", password_hash="x")
        tenant_a = Tenant(name="Tenant A")
        session.add_all([owner, tenant_a])
        await session.flush()
        chatter = Role(
            tenant_id=tenant_a.id, name="chatter", capabilities=["corpus.view", "chat.use"]
        )
        document = Document(
            tenant_id=tenant_a.id,
            name="alpha-guide.pdf",
            storage_key=f"{tenant_a.id}/doc-a/alpha-guide.pdf",
        )
        session.add_all([chatter, document])
        await session.flush()
        session.add(
            Chunk(
                tenant_id=tenant_a.id,
                document_id=document.id,
                position=0,
                content="alpha beta gamma",
                embedding=FakeEmbedder().embed(["alpha beta gamma"])[0],
            )
        )
        session.add(Membership(tenant_id=tenant_a.id, user_id=owner.id, role_id=chatter.id))
        await session.commit()
        return {
            "tenant_a": tenant_a.id,
            "owner": owner.id,
            "document": document.id,
        }


async def _seed_conversations(db, ids, *, count: int) -> list[str]:
    """Insert ``count`` conversations with distinct ``updated_at`` (oldest first)."""
    base = datetime(2026, 1, 1, tzinfo=UTC)
    async with db.session_factory() as session:
        rows = [
            Conversation(
                tenant_id=ids["tenant_a"],
                user_id=ids["owner"],
                title=f"c-{index}",
                created_at=base + timedelta(minutes=index),
                updated_at=base + timedelta(minutes=index),
            )
            for index in range(count)
        ]
        session.add_all(rows)
        await session.commit()
        return [str(row.id) for row in rows]


def _client(app):
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver")


def _cookie(token: str) -> dict[str, str]:
    return {"Cookie": f"raguard_session={token}"}


def _token(settings: Settings, *, user_id: uuid.UUID, tenant_id: uuid.UUID) -> str:
    return create_access_token(user_id=user_id, tenant_id=tenant_id, settings=settings)


async def _create_conversation(client, token, *, title: str) -> str:
    created = await client.post("/api/conversations", json={"title": title}, headers=_cookie(token))
    assert created.status_code == 201
    return created.json()["id"]


async def _chat(client, token, conversation_id, *, query: str = "alpha") -> None:
    response = await client.post(
        "/api/chat",
        json={"query": query, "conversation_id": conversation_id},
        headers=_cookie(token),
    )
    assert response.status_code == 200


async def test_conversation_list_without_params_is_unchanged(migrated_db):
    ids = await _seed(migrated_db)
    app, settings = _make_app(migrated_db)
    token = _token(settings, user_id=ids["owner"], tenant_id=ids["tenant_a"])
    async with _client(app) as client:
        await _create_conversation(client, token, title="First")
        await _create_conversation(client, token, title="Second")
        await _create_conversation(client, token, title="Third")
        listing = await client.get("/api/conversations", headers=_cookie(token))

    assert listing.status_code == 200
    body = listing.json()
    assert list(body) == ["conversations"]
    assert [row["title"] for row in body["conversations"]] == ["Third", "Second", "First"]
    for row in body["conversations"]:
        assert set(row) == {"id", "title", "created_at", "updated_at"}
    assert "tenant_id" not in listing.text and "user_id" not in listing.text


async def test_conversation_list_default_bound_and_pagination(migrated_db):
    ids = await _seed(migrated_db)
    seeded = await _seed_conversations(migrated_db, ids, count=101)
    app, settings = _make_app(migrated_db)
    token = _token(settings, user_id=ids["owner"], tenant_id=ids["tenant_a"])
    async with _client(app) as client:
        default = await client.get("/api/conversations", headers=_cookie(token))
        window = await client.get("/api/conversations?limit=2&offset=1", headers=_cookie(token))
        tail = await client.get("/api/conversations?offset=100", headers=_cookie(token))
        maximum = await client.get("/api/conversations?limit=500", headers=_cookie(token))

    assert default.status_code == 200
    default_ids = [row["id"] for row in default.json()["conversations"]]
    assert len(default_ids) == 100  # the default bound applies
    assert default_ids[:2] == [seeded[100], seeded[99]]
    assert default_ids[-1] == seeded[1]  # the oldest row falls outside the page
    assert [row["id"] for row in window.json()["conversations"]] == [seeded[99], seeded[98]]
    assert [row["id"] for row in tail.json()["conversations"]] == [seeded[0]]
    assert len(maximum.json()["conversations"]) == 101


async def test_conversation_list_rejects_invalid_bounds(migrated_db):
    ids = await _seed(migrated_db)
    seeded = await _seed_conversations(migrated_db, ids, count=3)
    app, settings = _make_app(migrated_db)
    token = _token(settings, user_id=ids["owner"], tenant_id=ids["tenant_a"])
    async with _client(app) as client:
        for query in OUT_OF_RANGE_BOUNDS:
            response = await client.get(f"/api/conversations?{query}", headers=_cookie(token))
            assert response.status_code == 422, query
            assert response.json()["error"]["code"] == "invalid_request", query
        for query in MALFORMED_BOUNDS:
            response = await client.get(f"/api/conversations?{query}", headers=_cookie(token))
            assert response.status_code == 400, query
            assert response.json()["error"]["code"] == "invalid_request", query
        still_there = await client.get("/api/conversations", headers=_cookie(token))

    assert [row["id"] for row in still_there.json()["conversations"]] == list(reversed(seeded))


async def test_conversation_detail_without_params_is_unchanged(migrated_db):
    ids = await _seed(migrated_db)
    app, settings = _make_app(migrated_db)
    token = _token(settings, user_id=ids["owner"], tenant_id=ids["tenant_a"])
    async with _client(app) as client:
        conversation_id = await _create_conversation(client, token, title="Thread")
        await _chat(client, token, conversation_id, query="alpha")
        await _chat(client, token, conversation_id, query="alpha")
        detail = await client.get(f"/api/conversations/{conversation_id}", headers=_cookie(token))

    assert detail.status_code == 200
    body = detail.json()
    assert set(body) == {"id", "title", "created_at", "updated_at", "messages"}
    assert [message["role"] for message in body["messages"]] == [
        "user",
        "assistant",
        "user",
        "assistant",
    ]
    assert [message["content"] for message in body["messages"]] == [
        "alpha",
        "Grounded [1].",
        "alpha",
        "Grounded [1].",
    ]
    for message in body["messages"]:
        assert set(message) == {"id", "role", "content", "citations", "created_at"}
    citation = body["messages"][1]["citations"][0]
    assert set(citation) == {"chunk_id", "document_id", "document_name", "position", "content"}


async def test_conversation_messages_paginate_with_limit_and_offset(migrated_db):
    ids = await _seed(migrated_db)
    app, settings = _make_app(migrated_db)
    token = _token(settings, user_id=ids["owner"], tenant_id=ids["tenant_a"])
    async with _client(app) as client:
        conversation_id = await _create_conversation(client, token, title="Thread")
        await _chat(client, token, conversation_id, query="alpha")
        await _chat(client, token, conversation_id, query="alpha")
        first = await client.get(
            f"/api/conversations/{conversation_id}?limit=2", headers=_cookie(token)
        )
        second = await client.get(
            f"/api/conversations/{conversation_id}?limit=2&offset=2", headers=_cookie(token)
        )
        beyond = await client.get(
            f"/api/conversations/{conversation_id}?offset=4", headers=_cookie(token)
        )

    assert first.status_code == 200
    assert [message["role"] for message in first.json()["messages"]] == ["user", "assistant"]
    assert [message["content"] for message in first.json()["messages"]] == [
        "alpha",
        "Grounded [1].",
    ]
    assert [message["role"] for message in second.json()["messages"]] == ["user", "assistant"]
    assert [message["content"] for message in second.json()["messages"]] == [
        "alpha",
        "Grounded [1].",
    ]
    assert first.json()["messages"][0]["id"] != second.json()["messages"][0]["id"]
    assert beyond.json()["messages"] == []
    assert beyond.json()["id"] == conversation_id
    assert beyond.json()["title"] == "Thread"


async def test_conversation_detail_rejects_invalid_bounds(migrated_db):
    ids = await _seed(migrated_db)
    app, settings = _make_app(migrated_db)
    token = _token(settings, user_id=ids["owner"], tenant_id=ids["tenant_a"])
    async with _client(app) as client:
        conversation_id = await _create_conversation(client, token, title="Thread")
        await _chat(client, token, conversation_id)
        for query in OUT_OF_RANGE_BOUNDS:
            response = await client.get(
                f"/api/conversations/{conversation_id}?{query}", headers=_cookie(token)
            )
            assert response.status_code == 422, query
            assert response.json()["error"]["code"] == "invalid_request", query
        for query in MALFORMED_BOUNDS:
            response = await client.get(
                f"/api/conversations/{conversation_id}?{query}", headers=_cookie(token)
            )
            assert response.status_code == 400, query
            assert response.json()["error"]["code"] == "invalid_request", query
        still_there = await client.get(
            f"/api/conversations/{conversation_id}", headers=_cookie(token)
        )

    assert [message["role"] for message in still_there.json()["messages"]] == ["user", "assistant"]
