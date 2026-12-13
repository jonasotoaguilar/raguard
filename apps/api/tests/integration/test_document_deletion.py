"""Integration tests: deletion purges stored citation payloads (S3, task T4).

``messages.citations`` is a JSONB snapshot that carries the chunk *content*, so
a deleted document must stop being retrievable through chat history on the
stored payload itself, not only through the read-time visibility filter. On
real migrated PostgreSQL with the fake adapters injected through the router
factories: deleting a document drops every stored citation referencing it
inside the same transaction, keeps the answer text and the still-existing
document's citations untouched, leaves no citation pointing at a missing
document, and leaves a conversation with no citation for the deleted document
byte-identical.
"""

import uuid

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from raguard_api.auth.jwt import create_access_token
from raguard_api.chat.contracts import FakeCompleter
from raguard_api.chat.models import Message
from raguard_api.chat.router import create_chat_router, create_conversations_router
from raguard_api.config import Settings, get_settings
from raguard_api.documents.contracts import FakeEmbedder, FakeJobQueue, FakeObjectStore
from raguard_api.documents.models import Chunk, Document
from raguard_api.documents.router import create_documents_router
from raguard_api.errors import register_error_handlers
from raguard_api.identity.models import Membership, Role, Tenant, User
from sqlalchemy import select, text

pytestmark = pytest.mark.integration

JWT_SECRET = "test-secret-0123456789abcdef1234"
DOC_A_CONTENT = "alpha beta gamma"
DOC_B_CONTENT = "alpha delta epsilon"
ANSWER_TEXT = "Both sources agree [1] [2]."


def _make_app(db, *, completer=None):
    completer = completer if completer is not None else FakeCompleter(ANSWER_TEXT)
    store = FakeObjectStore()
    queue = FakeJobQueue()
    settings = Settings(
        jwt_secret=JWT_SECRET, jwt_issuer="raguard-test", jwt_audience="raguard-api"
    )
    app = FastAPI()
    register_error_handlers(app)
    app.include_router(
        create_documents_router(
            session_factory=db.session_factory, settings=settings, store=store, queue=queue
        )
    )
    app.include_router(
        create_chat_router(
            session_factory=db.session_factory,
            settings=settings,
            embedder=FakeEmbedder(),
            completer=completer,
        )
    )
    app.include_router(create_conversations_router(session_factory=db.session_factory))
    app.dependency_overrides[get_settings] = lambda: settings
    return app, settings, store


async def _seed(db, *, doc_a_chunk: bool = True):
    """Tenant A: one admin (manage+view+chat) and two tenant-visible documents."""
    async with db.session_factory() as session:
        admin = User(email="admin-a@example.com", password_hash="x")
        tenant_a = Tenant(name="Tenant A")
        session.add_all([admin, tenant_a])
        await session.flush()
        admin_role = Role(
            tenant_id=tenant_a.id,
            name="admin",
            capabilities=["documents.manage", "corpus.view", "chat.use"],
        )
        session.add(admin_role)
        await session.flush()
        doc_a = Document(
            tenant_id=tenant_a.id,
            name="alpha-a.pdf",
            status="indexed",
            storage_key=f"{tenant_a.id}/doc-a/alpha-a.pdf",
            dispatch_ready=True,
        )
        doc_b = Document(
            tenant_id=tenant_a.id,
            name="alpha-b.pdf",
            status="indexed",
            storage_key=f"{tenant_a.id}/doc-b/alpha-b.pdf",
            dispatch_ready=True,
        )
        session.add_all([doc_a, doc_b])
        await session.flush()
        chunks = []
        if doc_a_chunk:
            chunks.append(
                Chunk(
                    tenant_id=tenant_a.id,
                    document_id=doc_a.id,
                    position=0,
                    content=DOC_A_CONTENT,
                    embedding=FakeEmbedder().embed([DOC_A_CONTENT])[0],
                )
            )
        chunks.append(
            Chunk(
                tenant_id=tenant_a.id,
                document_id=doc_b.id,
                position=0,
                content=DOC_B_CONTENT,
                embedding=FakeEmbedder().embed([DOC_B_CONTENT])[0],
            )
        )
        session.add_all(chunks)
        session.add(Membership(tenant_id=tenant_a.id, user_id=admin.id, role_id=admin_role.id))
        await session.commit()
        return {
            "tenant_a": tenant_a.id,
            "admin": admin.id,
            "doc_a": doc_a.id,
            "doc_b": doc_b.id,
            "doc_a_key": doc_a.storage_key,
        }


def _client(app):
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver")


def _cookie(token: str) -> dict[str, str]:
    return {"Cookie": f"raguard_session={token}"}


def _token(settings: Settings, *, user_id: uuid.UUID, tenant_id: uuid.UUID) -> str:
    return create_access_token(user_id=user_id, tenant_id=tenant_id, settings=settings)


async def _stored_citations(db, conversation_id) -> list[list[dict]]:
    """The raw JSONB citation payloads of one conversation, in position order."""
    async with db.session_factory() as session:
        rows = (
            (
                await session.execute(
                    select(Message)
                    .where(Message.conversation_id == uuid.UUID(str(conversation_id)))
                    .order_by(Message.position.asc())
                )
            )
            .scalars()
            .all()
        )
    return [list(row.citations) for row in rows]


async def _citations_pointing_at_missing_documents(db) -> int:
    """Count stored citations whose ``document_id`` has no documents row."""
    async with db.session_factory() as session:
        return (
            await session.execute(
                text(
                    """
                    SELECT count(*)
                      FROM messages AS m,
                           jsonb_array_elements(m.citations) AS entry
                     WHERE NOT EXISTS (
                         SELECT 1 FROM documents AS d
                          WHERE d.id = CAST(entry->>'document_id' AS uuid)
                     )
                    """
                )
            )
        ).scalar_one()


async def _start_citing_conversation(client, token, *, query="alpha") -> tuple[str, dict]:
    created = await client.post(
        "/api/conversations", json={"title": "Two sources"}, headers=_cookie(token)
    )
    conversation_id = created.json()["id"]
    chat = await client.post(
        "/api/chat",
        json={"query": query, "conversation_id": conversation_id},
        headers=_cookie(token),
    )
    return conversation_id, chat


async def test_delete_purges_deleted_document_citations_only(migrated_db):
    ids = await _seed(migrated_db)
    app, settings, _ = _make_app(migrated_db)
    token = _token(settings, user_id=ids["admin"], tenant_id=ids["tenant_a"])
    async with _client(app) as client:
        conversation_id, chat = await _start_citing_conversation(client, token)
        assert chat.status_code == 200
        asserted = {citation["document_id"] for citation in chat.json()["citations"]}
        assert asserted == {str(ids["doc_a"]), str(ids["doc_b"])}
        deleted = await client.delete(f"/api/documents/{ids['doc_a']}", headers=_cookie(token))
        assert deleted.status_code == 204
        detail = await client.get(f"/api/conversations/{conversation_id}", headers=_cookie(token))

    assert detail.status_code == 200
    messages = detail.json()["messages"]
    assert [message["role"] for message in messages] == ["user", "assistant"]
    assert messages[0]["content"] == "alpha"
    # The stored answer text is never rewritten by a document deletion.
    assert messages[1]["content"] == ANSWER_TEXT
    remaining = messages[1]["citations"]
    assert {citation["document_id"] for citation in remaining} == {str(ids["doc_b"])}
    assert [citation["content"] for citation in remaining] == [DOC_B_CONTENT]

    # The purge happened in the stored payload, not only in the read filter:
    # the deleted document's id and content are gone from the JSONB snapshot.
    stored = await _stored_citations(migrated_db, conversation_id)
    assert stored[0] == []  # the user turn never carried citations
    assert stored[1] == remaining
    assert str(ids["doc_a"]) not in repr(stored[1])
    assert DOC_A_CONTENT not in repr(stored[1])
    assert await _citations_pointing_at_missing_documents(migrated_db) == 0


async def test_delete_leaves_no_citation_pointing_at_a_missing_document(migrated_db):
    ids = await _seed(migrated_db)
    app, settings, _ = _make_app(migrated_db)
    token = _token(settings, user_id=ids["admin"], tenant_id=ids["tenant_a"])
    async with _client(app) as client:
        conversation_id, chat = await _start_citing_conversation(client, token)
        assert chat.status_code == 200
        first = await client.delete(f"/api/documents/{ids['doc_a']}", headers=_cookie(token))
        second = await client.delete(f"/api/documents/{ids['doc_b']}", headers=_cookie(token))
        detail = await client.get(f"/api/conversations/{conversation_id}", headers=_cookie(token))

    assert (first.status_code, second.status_code) == (204, 204)
    assert detail.status_code == 200
    messages = detail.json()["messages"]
    # Both cited documents are gone: no citation survives, the answer text does.
    assert messages[1]["content"] == ANSWER_TEXT
    assert messages[1]["citations"] == []
    stored = await _stored_citations(migrated_db, conversation_id)
    assert stored == [[], []]
    assert await _citations_pointing_at_missing_documents(migrated_db) == 0


async def test_delete_without_citations_leaves_history_identical(migrated_db):
    # doc_a is never cited (no chunks), so deleting it must not touch history.
    ids = await _seed(migrated_db, doc_a_chunk=False)
    app, settings, _ = _make_app(migrated_db, completer=FakeCompleter("Only [1]."))
    token = _token(settings, user_id=ids["admin"], tenant_id=ids["tenant_a"])
    async with _client(app) as client:
        conversation_id, chat = await _start_citing_conversation(client, token)
        assert chat.status_code == 200
        assert [c["document_id"] for c in chat.json()["citations"]] == [str(ids["doc_b"])]
        before = (
            await client.get(f"/api/conversations/{conversation_id}", headers=_cookie(token))
        ).json()
        deleted = await client.delete(f"/api/documents/{ids['doc_a']}", headers=_cookie(token))
        after = (
            await client.get(f"/api/conversations/{conversation_id}", headers=_cookie(token))
        ).json()

    assert deleted.status_code == 204
    assert after == before
    stored = await _stored_citations(migrated_db, conversation_id)
    assert [citation["document_id"] for citation in stored[1]] == [str(ids["doc_b"])]


async def test_delete_still_removes_row_chunks_and_object(migrated_db):
    """Previous deletion behavior (F1) is unchanged by the citation purge."""
    ids = await _seed(migrated_db)
    app, settings, store = _make_app(migrated_db)
    token = _token(settings, user_id=ids["admin"], tenant_id=ids["tenant_a"])
    async with _client(app) as client:
        response = await client.delete(f"/api/documents/{ids['doc_a']}", headers=_cookie(token))
        reread = await client.get(f"/api/documents/{ids['doc_a']}", headers=_cookie(token))
        listing = await client.get("/api/documents", headers=_cookie(token))

    assert response.status_code == 204
    assert reread.status_code == 404
    assert reread.json()["error"]["code"] == "not_found"
    assert store.deleted_keys == [ids["doc_a_key"]]
    assert [row["id"] for row in listing.json()["documents"]] == [str(ids["doc_b"])]
    async with migrated_db.session_factory() as session:
        remaining_documents = (await session.execute(select(Document.id))).scalars().all()
        remaining_chunks = (await session.execute(select(Chunk.document_id))).scalars().all()
    assert remaining_documents == [ids["doc_b"]]
    assert remaining_chunks == [ids["doc_b"]]
