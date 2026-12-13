"""Integration: ``raguard-reindex`` replaces chunks atomically on PostgreSQL (S5 RED).

Runs the reindex path against the real ``SqlAlchemyDispatchStore`` and the
shared ingestion claim: the previously stored chunks disappear in the same
transaction that inserts the re-embedded ones (single atomic commit), and a
stage failure ends ``failed`` with an allowlisted ``failure_reason`` and no
stale chunks left behind. Parser/embeddings/object-store stay the shared
package fakes, so no provider or network is touched.
"""

import uuid

import pytest
from raguard_api.documents.contracts import FakeEmbedder, FakeObjectStore, FakeParser
from raguard_api.documents.models import Chunk, Document
from raguard_api.identity.models import Tenant
from raguard_worker.jobs import SqlAlchemyDispatchStore
from raguard_worker.reindex import parse_arguments, reindex
from raguard_worker.settings import WorkerSettings
from sqlalchemy import select

pytestmark = pytest.mark.integration


async def _seed_indexed_document(db, *, status: str = "indexed") -> tuple[uuid.UUID, str]:
    """Seed one tenant + document with a stale chunk, mirroring a prior ingest."""
    async with db.session_factory() as session:
        tenant = Tenant(name="Tenant Reindex")
        session.add(tenant)
        await session.flush()
        document_id = uuid.uuid4()
        storage_key = f"{tenant.id}/{document_id}/notes.md"
        session.add(
            Document(
                id=document_id,
                tenant_id=tenant.id,
                name="notes.md",
                status=status,
                dispatch_ready=True,
                storage_key=storage_key,
            )
        )
        await session.flush()
        session.add(
            Chunk(
                tenant_id=tenant.id,
                document_id=document_id,
                position=0,
                content="stale chunk from the previous embedding model",
                embedding=[0.0] * 1024,
            )
        )
        await session.commit()
        return document_id, storage_key


def _ctx(db, *, object_store=None, embedder=None) -> dict:
    return {
        "settings": WorkerSettings(),
        "store": SqlAlchemyDispatchStore(db.session_factory),
        "object_store": object_store or FakeObjectStore(),
        "parser": FakeParser(),
        "embedder": embedder or FakeEmbedder(),
        "chunker": lambda text: [line for line in text.splitlines() if line.strip()],
    }


async def _chunks(db, document_id: uuid.UUID) -> list[tuple[int, str]]:
    async with db.session_factory() as session:
        rows = (
            (
                await session.execute(
                    select(Chunk).where(Chunk.document_id == document_id).order_by(Chunk.position)
                )
            )
            .scalars()
            .all()
        )
        return [(chunk.position, chunk.content) for chunk in rows]


async def test_reindex_replaces_the_previous_chunks_in_one_commit(migrated_db) -> None:
    document_id, storage_key = await _seed_indexed_document(migrated_db)
    object_store = FakeObjectStore()
    object_store.put(storage_key, b"# reintroduced title\nre-embedded body")
    lines: list[str] = []

    exit_code = await reindex(
        _ctx(migrated_db, object_store=object_store),
        parse_arguments(["--document", str(document_id)]),
        out=lines.append,
    )

    assert exit_code == 0
    assert lines[-1] == "raguard-reindex: documents=1 reindexed=1 failed=0 skipped=0"
    async with migrated_db.session_factory() as session:
        row = await session.get(Document, document_id)
        assert row.status == "indexed"
        assert row.failure_reason is None
    assert await _chunks(migrated_db, document_id) == [
        (0, "# reintroduced title"),
        (1, "re-embedded body"),
    ]


async def test_failed_reindex_ends_failed_without_stale_chunks(migrated_db) -> None:
    document_id, storage_key = await _seed_indexed_document(migrated_db)
    object_store = FakeObjectStore()
    object_store.put(storage_key, b"body that cannot be embedded")

    class FailingEmbedder:
        def embed(self, texts):
            raise RuntimeError("embedding provider down")

    lines: list[str] = []

    exit_code = await reindex(
        _ctx(migrated_db, object_store=object_store, embedder=FailingEmbedder()),
        parse_arguments(["--all"]),
        out=lines.append,
    )

    assert exit_code == 1
    assert lines[0] == f"raguard-reindex: document_id={document_id} status=failed reason=limit"
    async with migrated_db.session_factory() as session:
        row = await session.get(Document, document_id)
        assert row.status == "failed"
        assert row.failure_reason == "limit"
    assert await _chunks(migrated_db, document_id) == []
