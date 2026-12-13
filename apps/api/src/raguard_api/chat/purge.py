"""Purge the stored citation payloads of a deleted document (S3).

``messages.citations`` is a JSONB snapshot that carries the chunk *content*, so
deleting a document must also drop every citation referencing it: otherwise the
deleted document's text stays retrievable through chat history. The answer text
and the citations of still-existing documents are never rewritten, and the
purge runs inside the caller's transaction so a rolled-back deletion leaves the
history exactly as it was. Entries that do not parse as a citation object are
left alone: they belong to no document and are not this purge's business.
"""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from raguard_api.chat.models import Message


async def purge_document_citations(
    session: AsyncSession, *, tenant_id: uuid.UUID, document_id: uuid.UUID
) -> None:
    """Remove every stored citation whose ``document_id`` is ``document_id``."""
    target = str(document_id)
    # JSONB containment (``@>``) narrows the scan to the messages that actually
    # cite this document, so trailing citations of other documents are never
    # loaded, rewritten, or re-ordered.
    rows = (
        await session.execute(
            select(Message).where(
                Message.tenant_id == tenant_id,
                Message.citations.contains([{"document_id": target}]),
            )
        )
    ).scalars()
    for row in rows:
        stored = row.citations if isinstance(row.citations, list) else []
        kept = [
            entry
            for entry in stored
            if not (isinstance(entry, dict) and entry.get("document_id") == target)
        ]
        if len(kept) != len(stored):
            row.citations = kept
