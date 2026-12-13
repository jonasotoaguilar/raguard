"""``raguard-reindex``: re-embed already-ingested documents from stored sources (S5).

The console script re-parses, re-chunks and re-embeds each target document
through the same pipeline the ingestion job uses — ``PdfMarkdownParser``,
``make_chunker``, ``create_embedder`` and the ``DocumentClaim`` atomic replace
from ``jobs.py`` — so there is one ingestion implementation, not a second one.
The claim deletes the old chunks, inserts every new chunk and flips the status
in one transaction under the document row lock: readers see either the whole
old set or the whole new set, never a partial replacement. A document ends
``indexed`` (chunks replaced) or ``failed`` with the existing allowlisted
``failure_reason`` (old chunks cleared, matching ingestion).

Selection is explicit: ``--all`` reindexes every ``indexed`` document in scope
(optionally narrowed with ``--tenant``), ``--document`` targets one document by
id. ``--dry-run`` lists the targets and mutates nothing.

Exit codes: ``0`` success, ``2`` invalid arguments or unknown document, ``1``
at least one document failed.
"""

import asyncio
import logging
import sys
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol

from raguard_worker.jobs import (
    _MAX_JITTER,
    DocumentClaim,
    DocumentState,
    NewChunk,
    call_with_retries,
)
from raguard_worker.parsers import parse_failure_reason
from raguard_worker.settings import startup

logger = logging.getLogger("raguard_worker.reindex")

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_INVALID = 2

_USAGE = """usage: raguard-reindex (--all | --document UUID) [--tenant UUID] [--dry-run]

Re-embed raguard documents from their stored source objects.

  --all             reindex every indexed document in scope
  --document UUID   reindex one document by id
  --tenant UUID     restrict the scope to one tenant
  --dry-run         list the documents that would be reindexed
  -h, --help        show this help
"""


class ReindexArgumentError(ValueError):
    """Invalid command line: the CLI exits 2 without touching any document."""


class UnknownDocumentError(LookupError):
    """The requested document does not exist in the requested tenant scope."""


class ReindexConfigurationError(RuntimeError):
    """The worker environment cannot be built: the CLI exits 2."""


@dataclass(frozen=True)
class ReindexRequest:
    """Parsed command line: one selection mode plus the optional scope/dry-run."""

    all_documents: bool
    document_id: uuid.UUID | None
    tenant_id: uuid.UUID | None
    dry_run: bool


@dataclass(frozen=True)
class DocumentResult:
    """Outcome of one document: ``indexed`` | ``failed`` | ``skipped``."""

    document_id: uuid.UUID
    status: str
    failure_reason: str | None = None


class ReindexStore(Protocol):
    """Persistence seam: unlocked reads for selection, a locked claim to replace."""

    async def fetch(self, document_id: uuid.UUID) -> DocumentState | None: ...
    async def list_indexed(self, *, tenant_id: uuid.UUID | None) -> Sequence[DocumentState]: ...
    async def lock_for_process(self, document_id: uuid.UUID) -> DocumentClaim | None: ...


def _uuid_argument(flag: str, raw: str) -> uuid.UUID:
    try:
        return uuid.UUID(raw)
    except ValueError as exc:
        raise ReindexArgumentError(f"{flag} requires a UUID: {raw!r}") from exc


def parse_arguments(argv: Sequence[str]) -> ReindexRequest:
    """Parse the explicit flags; no environment or database access happens here."""
    all_documents = False
    document_id: uuid.UUID | None = None
    tenant_id: uuid.UUID | None = None
    dry_run = False
    index = 0
    while index < len(argv):
        token = argv[index]
        if token == "--all":
            all_documents = True
        elif token == "--dry-run":
            dry_run = True
        elif token in ("--document", "--tenant"):
            index += 1
            if index == len(argv):
                raise ReindexArgumentError(f"{token} requires a value")
            value = _uuid_argument(token, argv[index])
            if token == "--document":
                if document_id is not None:
                    raise ReindexArgumentError("--document given more than once")
                document_id = value
            else:
                if tenant_id is not None:
                    raise ReindexArgumentError("--tenant given more than once")
                tenant_id = value
        else:
            raise ReindexArgumentError(f"unknown argument: {token!r}")
        index += 1
    if all_documents and document_id is not None:
        raise ReindexArgumentError("--all and --document are mutually exclusive")
    if not all_documents and document_id is None:
        raise ReindexArgumentError("require --all or --document")
    return ReindexRequest(
        all_documents=all_documents,
        document_id=document_id,
        tenant_id=tenant_id,
        dry_run=dry_run,
    )


async def _select_targets(store: ReindexStore, request: ReindexRequest) -> Sequence[DocumentState]:
    """Resolve the request to documents; an out-of-scope id is an unknown document."""
    if request.document_id is not None:
        state = await store.fetch(request.document_id)
        if state is None or (
            request.tenant_id is not None and state.tenant_id != request.tenant_id
        ):
            raise UnknownDocumentError(f"document not found: {request.document_id}")
        return [state]
    return await store.list_indexed(tenant_id=request.tenant_id)


async def _commit_failed(
    claim: DocumentClaim, state: DocumentState, reason: str, log
) -> DocumentResult:
    """Write the allowlisted terminal failure (clearing stale chunks, as ingestion does)."""
    await claim.commit_failed(reason)
    log.error("reindex failure document_id=%s reason=%s", state.document_id, reason)
    return DocumentResult(document_id=state.document_id, status="failed", failure_reason=reason)


async def reindex_document(ctx: dict, state: DocumentState) -> DocumentResult:
    """Re-parse, re-chunk and re-embed one document; replace its chunks atomically.

    Returns ``indexed`` after one commit carrying every new chunk,
    ``failed`` with the allowlisted reason after the bounded provider retries
    are spent, or ``skipped`` when the row vanished before the lock. Parsing,
    chunking and embedding reuse the ingestion call sites, so a provider 429
    still honors its bounded Retry-After.
    """
    settings = ctx["settings"]
    log = ctx.get("logger", logger)
    claim = await ctx["store"].lock_for_process(state.document_id)
    if claim is None:
        log.warning("reindex skipped document_id=%s reason=row_vanished", state.document_id)
        return DocumentResult(document_id=state.document_id, status="skipped")
    try:
        try:
            data = await asyncio.to_thread(ctx["object_store"].get, state.storage_key)
        except Exception:
            return await _commit_failed(claim, state, "source_missing", log)
        try:
            text = await call_with_retries(
                lambda: asyncio.to_thread(ctx["parser"].parse, data),
                attempts=settings.provider_attempts,
                max_jitter=_MAX_JITTER,
                max_retry_after=settings.max_retry_after_seconds,
            )
        except Exception as exc:
            return await _commit_failed(claim, state, parse_failure_reason(exc), log)
        try:
            parts = ctx["chunker"](text)
        except Exception as exc:
            # Chunking is deterministic pure logic: terminal, no retry budget.
            return await _commit_failed(claim, state, parse_failure_reason(exc), log)
        try:
            vectors = await call_with_retries(
                lambda: asyncio.to_thread(ctx["embedder"].embed, parts),
                attempts=settings.provider_attempts,
                max_jitter=_MAX_JITTER,
                max_retry_after=settings.max_retry_after_seconds,
            )
        except Exception:
            return await _commit_failed(claim, state, "limit", log)
        await claim.commit_indexed(
            [
                NewChunk(content=part, embedding=vector)
                for part, vector in zip(parts, vectors, strict=True)
            ]
        )
        log.info("document reindexed document_id=%s chunks=%s", state.document_id, len(parts))
        return DocumentResult(document_id=state.document_id, status="indexed")
    finally:
        await claim.close()


async def reindex(ctx: dict, request: ReindexRequest, *, out: Callable[[str], None] = print) -> int:
    """Run the request over its targets and return the process exit code."""
    store: ReindexStore = ctx["store"]
    targets = await _select_targets(store, request)
    if request.dry_run:
        for state in targets:
            out(
                "raguard-reindex: would reindex "
                f"document_id={state.document_id} tenant_id={state.tenant_id} "
                f"status={state.status}"
            )
        out(f"raguard-reindex: documents={len(targets)} dry_run=1")
        return EXIT_OK

    reindexed = failed = skipped = 0
    for state in targets:
        result = await reindex_document(ctx, state)
        if result.status == "skipped":
            skipped += 1
            out(f"raguard-reindex: document_id={result.document_id} status=skipped")
        elif result.failure_reason is not None:
            failed += 1
            out(
                f"raguard-reindex: document_id={result.document_id} "
                f"status=failed reason={result.failure_reason}"
            )
        else:
            reindexed += 1
            out(f"raguard-reindex: document_id={result.document_id} status=indexed")
    out(
        f"raguard-reindex: documents={len(targets)} reindexed={reindexed} "
        f"failed={failed} skipped={skipped}"
    )
    return EXIT_FAILED if failed else EXIT_OK


async def _run(request: ReindexRequest, *, ctx: dict | None, out: Callable[[str], None]) -> int:
    """Run against an injected context or the env-built worker runtime (disposed here)."""
    owned = ctx is None
    if ctx is None:
        # Same adapters as the Arq worker (settings.startup), so a reindex uses
        # the configured parser bounds, chunker parameters, and embedder.
        ctx = {}
        try:
            await startup(ctx)
        except Exception as exc:
            raise ReindexConfigurationError(str(exc)) from exc
    try:
        return await reindex(ctx, request, out=out)
    finally:
        if owned:
            await ctx["store"].dispose()


def main(
    argv: Sequence[str] | None = None,
    *,
    ctx: dict | None = None,
    out: Callable[[str], None] = print,
) -> int:
    """Console-script entrypoint (``raguard-reindex``): exits 0/1/2 per S5."""
    tokens = list(sys.argv[1:] if argv is None else argv)
    if any(token in ("-h", "--help") for token in tokens):
        out(_USAGE)
        return EXIT_OK
    try:
        request = parse_arguments(tokens)
    except ReindexArgumentError as exc:
        print(f"raguard-reindex: {exc}", file=sys.stderr)
        return EXIT_INVALID
    try:
        return asyncio.run(_run(request, ctx=ctx, out=out))
    except (UnknownDocumentError, ReindexConfigurationError) as exc:
        print(f"raguard-reindex: {exc}", file=sys.stderr)
        return EXIT_INVALID
    except Exception:
        logger.exception("reindex failed")
        return EXIT_FAILED
