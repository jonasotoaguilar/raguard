"""Append-only per-tenant usage metering: the ``usage_events`` model (S11).

The kind vocabulary is the single source for the metered event names: the ORM
CHECK constraint is generated from the same members, so a new metered kind
always requires an explicit migration — a usage row can never appear with an
unnamed kind by accident. Tokens are non-null and default to zero because a
provider response without usage data is metered as zeros, never as a failure.
"""

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, Text, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column

from raguard_api.db import Base


class UsageKind(StrEnum):
    """The closed allowlist of metered usage kinds (S11)."""

    chat_completion = "chat_completion"


# Mirrors apps/api/alembic/versions/0008_usage_events.py exactly.
_KIND_ALLOWLIST_SQL = "kind IN (" + ", ".join(f"'{kind.value}'" for kind in UsageKind) + ")"


class UsageEvent(Base):
    """One metered provider call, tenant-scoped and append-only."""

    __tablename__ = "usage_events"
    __table_args__ = (
        CheckConstraint(_KIND_ALLOWLIST_SQL, name="ck_usage_events_kind"),
        Index("ix_usage_events_tenant_created_at", "tenant_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("tenants.id", name="fk_usage_events_tenant_id"), nullable=False
    )
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    # Nullable: a completer that reports no usage metadata leaves the model
    # unknown, and the row then carries zeros instead of inventing a name.
    model: Mapped[str | None] = mapped_column(Text, nullable=True)
    prompt_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    completion_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
