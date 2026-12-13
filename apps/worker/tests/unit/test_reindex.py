"""Unit tests for the ``raguard-reindex`` console script (S5 RED).

Covers argument validation (exit 2, no I/O), dry-run listing (no mutation),
per-document atomic replacement through the shared ingestion claim, failure
accounting (exit 1 plus the allowlisted ``failure_reason``) and tenant
scoping. Parser/embeddings/object-store are the shared package fakes, so no
provider, network, or database is touched.
"""

import uuid
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from raguard_api.documents.contracts import (
    FAILURE_REASONS,
    FakeEmbedder,
    FakeObjectStore,
    FakeParser,
)
from raguard_worker.jobs import DocumentState, NewChunk
from raguard_worker.reindex import main, parse_arguments, reindex
from raguard_worker.settings import WorkerSettings

pytestmark = pytest.mark.unit


def state(*, status: str = "pending") -> DocumentState:
    """One seeded row view; the same shape the dispatch seam yields."""
    return DocumentState(
        document_id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        name="notes.md",
        status=status,
        failure_reason="malformed" if status == "failed" else None,
        dispatch_ready=True,
        storage_key=f"{uuid.uuid4()}/notes.md",
        created_at=datetime.now(UTC),
    )


class FakeClaim:
    """In-memory DocumentClaim recording every commit for behavioral asserts."""

    def __init__(self, document_state: DocumentState | None) -> None:
        self.state = document_state
        self.indexed_calls: list[list[NewChunk]] = []
        self.failed_calls: list[str] = []
        self.closed = False

    async def commit_indexed(self, chunks) -> None:
        self.indexed_calls.append(list(chunks))

    async def commit_failed(self, reason: str) -> None:
        self.failed_calls.append(reason)

    async def close(self) -> None:
        self.closed = True


class FakeReindexStore:
    """In-memory store over seeded rows: fetch, list_indexed, locked claims."""

    def __init__(self, documents, claims: dict | None = None) -> None:
        self.documents = list(documents)
        self.claims = claims or {}
        self.lock_calls: list[uuid.UUID] = []
        self.list_calls: list[uuid.UUID | None] = []

    async def fetch(self, document_id: uuid.UUID):
        for document in self.documents:
            if document.document_id == document_id:
                return document
        return None

    async def list_indexed(self, *, tenant_id: uuid.UUID | None):
        self.list_calls.append(tenant_id)
        return [
            document
            for document in self.documents
            if document.status == "indexed"
            and (tenant_id is None or document.tenant_id == tenant_id)
        ]

    async def lock_for_process(self, document_id: uuid.UUID):
        self.lock_calls.append(document_id)
        return self.claims.get(document_id)


def environment(documents, claims, *, embedder=None, parser=None, object_store=None) -> dict:
    """Reindex job context mirroring the ingestion ctx seam (shared fakes)."""
    return {
        "settings": WorkerSettings(),
        "store": FakeReindexStore(documents, claims),
        "object_store": object_store or FakeObjectStore(),
        "parser": parser or FakeParser(),
        "embedder": embedder or FakeEmbedder(),
        "chunker": lambda text: [line for line in text.splitlines() if line.strip()],
    }


def test_requires_exactly_one_selection_and_exits_two(capsys) -> None:
    environment_ctx = environment([], {})
    lines: list[str] = []

    assert main([], ctx=environment_ctx, out=lines.append) == 2
    assert "require --all or --document" in capsys.readouterr().err

    assert (
        main(
            ["--all", "--document", str(uuid.uuid4())],
            ctx=environment_ctx,
            out=lines.append,
        )
        == 2
    )
    assert "--all and --document are mutually exclusive" in capsys.readouterr().err

    assert lines == []
    assert environment_ctx["store"].lock_calls == []


def test_rejects_unknown_flags_and_malformed_values(capsys) -> None:
    environment_ctx = environment([], {})
    lines: list[str] = []

    assert main(["--frobnicate"], ctx=environment_ctx, out=lines.append) == 2
    assert "unknown argument: '--frobnicate'" in capsys.readouterr().err

    assert main(["--document", "not-a-uuid"], ctx=environment_ctx, out=lines.append) == 2
    assert "--document requires a UUID: 'not-a-uuid'" in capsys.readouterr().err

    assert main(["--all", "--tenant"], ctx=environment_ctx, out=lines.append) == 2
    assert "--tenant requires a value" in capsys.readouterr().err

    assert lines == []


def test_help_prints_usage_and_exits_zero() -> None:
    lines: list[str] = []

    assert main(["--help"], ctx={}, out=lines.append) == 0
    assert any(line.startswith("usage: raguard-reindex") for line in lines)


def test_dry_run_lists_indexed_targets_without_locking_or_committing() -> None:
    indexed = state(status="indexed")
    failed = state(status="failed")
    claim = FakeClaim(indexed)
    environment_ctx = environment([indexed, failed], {indexed.document_id: claim})
    lines: list[str] = []

    assert main(["--all", "--dry-run"], ctx=environment_ctx, out=lines.append) == 0

    assert lines == [
        "raguard-reindex: would reindex "
        f"document_id={indexed.document_id} tenant_id={indexed.tenant_id} status=indexed",
        "raguard-reindex: documents=1 dry_run=1",
    ]
    assert environment_ctx["store"].lock_calls == []
    assert claim.indexed_calls == [] and claim.failed_calls == []


def test_replaces_every_chunk_in_one_atomic_commit() -> None:
    document = state(status="indexed")
    claim = FakeClaim(document)
    object_store = FakeObjectStore()
    object_store.put(document.storage_key, b"# new title\nreplacement body")
    environment_ctx = environment(
        [document], {document.document_id: claim}, object_store=object_store
    )
    lines: list[str] = []

    assert (
        main(["--document", str(document.document_id)], ctx=environment_ctx, out=lines.append) == 0
    )

    parts = ["# new title", "replacement body"]
    vectors = FakeEmbedder().embed(parts)
    assert claim.indexed_calls == [
        [NewChunk(parts[index], vectors[index]) for index in range(len(parts))]
    ]
    assert claim.failed_calls == []
    assert claim.closed
    assert lines == [
        f"raguard-reindex: document_id={document.document_id} status=indexed",
        "raguard-reindex: documents=1 reindexed=1 failed=0 skipped=0",
    ]


def test_failure_accounting_exits_one_and_writes_allowlisted_reasons() -> None:
    broken = state(status="indexed")
    healthy = state(status="indexed")

    class TextKeyedEmbedder(FakeEmbedder):
        def embed(self, texts):
            if any("boom" in text for text in texts):
                raise RuntimeError("embedding provider down")
            return super().embed(texts)

    object_store = FakeObjectStore()
    object_store.put(broken.storage_key, b"boom")
    object_store.put(healthy.storage_key, b"fine")
    claims = {broken.document_id: FakeClaim(broken), healthy.document_id: FakeClaim(healthy)}
    environment_ctx = environment(
        [broken, healthy],
        claims,
        embedder=TextKeyedEmbedder(),
        object_store=object_store,
    )
    lines: list[str] = []

    assert main(["--all"], ctx=environment_ctx, out=lines.append) == 1

    assert claims[broken.document_id].failed_calls == ["limit"]
    assert claims[broken.document_id].failed_calls[0] in FAILURE_REASONS
    assert claims[broken.document_id].indexed_calls == []
    assert claims[healthy.document_id].indexed_calls  # the healthy document still completed
    assert claims[healthy.document_id].failed_calls == []
    assert lines == [
        f"raguard-reindex: document_id={broken.document_id} status=failed reason=limit",
        f"raguard-reindex: document_id={healthy.document_id} status=indexed",
        "raguard-reindex: documents=2 reindexed=1 failed=1 skipped=0",
    ]


def test_parse_failure_ends_malformed() -> None:
    document = state(status="indexed")

    class FailingParser:
        def parse(self, data: bytes) -> str:
            raise RuntimeError("parse failed")

    claim = FakeClaim(document)
    object_store = FakeObjectStore()
    object_store.put(document.storage_key, b"data")
    environment_ctx = environment(
        [document],
        {document.document_id: claim},
        parser=FailingParser(),
        object_store=object_store,
    )

    assert main(["--document", str(document.document_id)], ctx=environment_ctx) == 1

    assert claim.failed_calls == ["malformed"]
    assert claim.indexed_calls == []


def test_missing_source_object_ends_failed_source_missing() -> None:
    document = state(status="indexed")
    claim = FakeClaim(document)
    environment_ctx = environment([document], {document.document_id: claim})  # no object stored
    lines: list[str] = []

    assert (
        main(["--document", str(document.document_id)], ctx=environment_ctx, out=lines.append) == 1
    )

    assert claim.failed_calls == ["source_missing"]
    assert claim.indexed_calls == []
    assert lines == [
        f"raguard-reindex: document_id={document.document_id} status=failed reason=source_missing",
        "raguard-reindex: documents=1 reindexed=0 failed=1 skipped=0",
    ]


def test_unknown_document_exits_two_without_locking(capsys) -> None:
    missing = uuid.uuid4()
    environment_ctx = environment([], {})
    lines: list[str] = []

    assert main(["--document", str(missing)], ctx=environment_ctx, out=lines.append) == 2

    assert capsys.readouterr().err == f"raguard-reindex: document not found: {missing}\n"
    assert environment_ctx["store"].lock_calls == []
    assert lines == []


def test_document_outside_the_requested_tenant_is_unknown(capsys) -> None:
    document = state(status="indexed")
    claim = FakeClaim(document)
    environment_ctx = environment([document], {document.document_id: claim})
    other_tenant = uuid.uuid4()

    assert (
        main(
            ["--document", str(document.document_id), "--tenant", str(other_tenant)],
            ctx=environment_ctx,
        )
        == 2
    )

    assert f"document not found: {document.document_id}" in capsys.readouterr().err
    assert environment_ctx["store"].lock_calls == []
    assert claim.indexed_calls == [] and claim.failed_calls == []


def test_tenant_scopes_the_all_selection() -> None:
    tenant_a = uuid.uuid4()
    document_a = replace(state(status="indexed"), tenant_id=tenant_a)
    document_b = state(status="indexed")  # a different, random tenant
    claims = {
        document_a.document_id: FakeClaim(document_a),
        document_b.document_id: FakeClaim(document_b),
    }
    object_store = FakeObjectStore()
    object_store.put(document_a.storage_key, b"alpha")
    object_store.put(document_b.storage_key, b"beta")
    environment_ctx = environment([document_a, document_b], claims, object_store=object_store)
    lines: list[str] = []

    assert main(["--all", "--tenant", str(tenant_a)], ctx=environment_ctx, out=lines.append) == 0

    assert environment_ctx["store"].list_calls == [tenant_a]
    assert claims[document_a.document_id].indexed_calls
    assert claims[document_b.document_id].indexed_calls == []
    assert lines == [
        f"raguard-reindex: document_id={document_a.document_id} status=indexed",
        "raguard-reindex: documents=1 reindexed=1 failed=0 skipped=0",
    ]


async def test_document_deleted_before_the_lock_is_skipped() -> None:
    document = state(status="indexed")
    # The row vanished between selection and the row lock: no claim, no mutation.
    environment_ctx = environment([document], {})
    lines: list[str] = []

    exit_code = await reindex(
        environment_ctx,
        parse_arguments(["--document", str(document.document_id)]),
        out=lines.append,
    )

    assert exit_code == 0
    assert lines == [
        f"raguard-reindex: document_id={document.document_id} status=skipped",
        "raguard-reindex: documents=1 reindexed=0 failed=0 skipped=1",
    ]
