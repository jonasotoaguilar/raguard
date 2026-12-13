"""Append-only audit trail of privileged actions (S1).

Revision ID: 0007
Revises: 0006

- audit_events: one row per privileged mutation, written inside the mutation's
  own transaction so a rolled-back mutation leaves no row. ``action`` is a
  closed allowlist of dotted names mirroring ``raguard_api.audit.AuditAction``
  (the CHECK is generated from the same list, like the documents status
  constraint); ``metadata`` is a non-null JSONB object defaulting to ``{}``;
  ``actor_user_id`` and ``target_id`` are nullable because login and
  target-less actions have no target and system-triggered rows have no actor.
  The tenant-leading index serves the newest-first ``GET /api/org/audit`` read,
  and the table is append-only: no update or delete path exists in the API.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | tuple[str, ...] | None = None
depends_on: str | tuple[str, ...] | None = None

# Mirrors raguard_api.audit.models.AuditAction; kept as literals so the
# migration stays a historical snapshot even when the allowlist grows.
_ACTION_ALLOWLIST_SQL = (
    "action IN ('user.created', 'user.capabilities_updated', "
    "'membership.role_updated', 'document.visibility_updated', "
    "'document.grant_created', 'document.grant_deleted', 'document.deleted', "
    "'auth.login_succeeded')"
)


def upgrade() -> None:
    op.create_table(
        "audit_events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("actor_user_id", sa.Uuid(), nullable=True),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("target_type", sa.Text(), nullable=False),
        sa.Column("target_id", sa.Text(), nullable=True),
        sa.Column(
            "metadata",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="pk_audit_events"),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], name="fk_audit_events_tenant_id"),
        sa.ForeignKeyConstraint(
            ["actor_user_id"], ["users.id"], name="fk_audit_events_actor_user_id"
        ),
        sa.CheckConstraint(_ACTION_ALLOWLIST_SQL, name="ck_audit_events_action"),
    )
    op.create_index(
        "ix_audit_events_tenant_created_at",
        "audit_events",
        ["tenant_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_audit_events_tenant_created_at", table_name="audit_events")
    op.drop_table("audit_events")
