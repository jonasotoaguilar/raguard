"""Append-only audit trail: the ``audit_events`` model and its closed vocabulary (S1).

The vocabulary is the single source for the dotted action names: the ORM CHECK
constraint and the caller-facing ``AuditAction`` enumeration are generated from
the same members, so a new action always requires an explicit migration — the
audit trail can never grow an unnamed action by accident.
"""

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Text, Uuid, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from raguard_api.db import Base


class AuditAction(StrEnum):
    """The closed allowlist of audited privileged actions (S1)."""

    user_created = "user.created"
    user_capabilities_updated = "user.capabilities_updated"
    membership_role_updated = "membership.role_updated"
    document_visibility_updated = "document.visibility_updated"
    document_grant_created = "document.grant_created"
    document_grant_deleted = "document.grant_deleted"
    document_deleted = "document.deleted"
    auth_login_succeeded = "auth.login_succeeded"


# Mirrors apps/api/alembic/versions/0007_audit_events.py exactly.
_ACTION_ALLOWLIST_SQL = (
    "action IN (" + ", ".join(f"'{action.value}'" for action in AuditAction) + ")"
)


class AuditEvent(Base):
    """One audited privileged action, tenant-scoped and append-only."""

    __tablename__ = "audit_events"
    __table_args__ = (
        CheckConstraint(_ACTION_ALLOWLIST_SQL, name="ck_audit_events_action"),
        Index("ix_audit_events_tenant_created_at", "tenant_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("tenants.id", name="fk_audit_events_tenant_id"), nullable=False
    )
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", name="fk_audit_events_actor_user_id"), nullable=True
    )
    action: Mapped[str] = mapped_column(Text, nullable=False)
    target_type: Mapped[str] = mapped_column(Text, nullable=False)
    target_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The column is named ``metadata`` (S1); the attribute cannot be, because
    # ``metadata`` is reserved on declarative models for the MetaData object.
    event_metadata: Mapped[dict] = mapped_column(
        "metadata",
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
