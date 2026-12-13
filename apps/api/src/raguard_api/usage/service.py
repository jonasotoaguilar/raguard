"""The single usage writer (S11): one row on the caller's session and transaction.

Deliberately narrow, like the audit writer: it takes the session the request
already holds, adds one ``usage_events`` row, and flushes it into that same
transaction. It never opens its own session, commits, or rolls back, so the
metered row commits with the work it describes. Missing token counts are
recorded as zeros: a provider response without usage data must never fail the
request it belongs to.
"""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from raguard_api.usage.models import UsageEvent, UsageKind


async def record_chat_completion(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    model: str | None = None,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
) -> UsageEvent:
    """Append one metered ``chat_completion`` row to the caller's transaction."""
    event = UsageEvent(
        tenant_id=tenant_id,
        kind=UsageKind.chat_completion.value,
        model=model,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
    )
    session.add(event)
    # Surface an insert failure now, inside the request's transaction, instead
    # of discovering it at commit or losing the row silently.
    await session.flush()
    return event
