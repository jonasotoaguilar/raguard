"""The single audit writer (S1): one row on the caller's session and transaction.

Deliberately narrow: it takes the session the mutation already holds, adds one
``audit_events`` row, and flushes it into that same transaction. It never opens
its own session, commits, or rolls back, so the audit row and the mutation it
describes either both commit or both disappear — a rolled-back mutation leaves
no audit row, and a failed insert fails the mutation instead of losing the
record silently. Callers pass only allowlisted ``AuditAction`` members; an
unknown action is rejected here rather than reaching the database CHECK.
"""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from raguard_api.audit.models import AuditAction, AuditEvent


async def record_audit_event(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    actor_user_id: uuid.UUID | None,
    action: AuditAction,
    target_type: str,
    target_id: str | uuid.UUID | None = None,
    metadata: dict | None = None,
) -> AuditEvent:
    """Append one audit row to the caller's transaction and return it."""
    event = AuditEvent(
        tenant_id=tenant_id,
        actor_user_id=actor_user_id,
        action=AuditAction(action).value,
        target_type=target_type,
        target_id=None if target_id is None else str(target_id),
        event_metadata=dict(metadata) if metadata is not None else {},
    )
    session.add(event)
    # Surface an insert failure now, inside the mutation's transaction: the
    # mutation must fail with the audit write, never commit without it.
    await session.flush()
    return event
