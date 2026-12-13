"""Per-tenant usage metering (S11).

Revision ID: 0008
Revises: 0007

- usage_events: one row per metered provider call, written inside the calling
  request's transaction so the record commits with the work it describes.
  ``kind`` is a closed allowlist mirroring ``raguard_api.usage.UsageKind`` (the
  CHECK is generated from the same list, like the audit action constraint);
  ``model`` is nullable because a provider response without usage data leaves
  the model unknown; ``prompt_tokens``/``completion_tokens`` are non-null and
  default to ``0`` so such a response is metered as zeros instead of failing
  the request. The tenant-leading index serves the windowed
  ``GET /api/org/usage`` aggregate, and the table is append-only: no update or
  delete path exists in the API.
"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | tuple[str, ...] | None = None
depends_on: str | tuple[str, ...] | None = None

# Mirrors raguard_api.usage.models.UsageKind; kept as literals so the
# migration stays a historical snapshot even when the allowlist grows.
_KIND_ALLOWLIST_SQL = "kind IN ('chat_completion')"


def upgrade() -> None:
    op.create_table(
        "usage_events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=True),
        sa.Column("prompt_tokens", sa.Integer(), server_default="0", nullable=False),
        sa.Column("completion_tokens", sa.Integer(), server_default="0", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="pk_usage_events"),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], name="fk_usage_events_tenant_id"),
        sa.CheckConstraint(_KIND_ALLOWLIST_SQL, name="ck_usage_events_kind"),
    )
    op.create_index(
        "ix_usage_events_tenant_created_at",
        "usage_events",
        ["tenant_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_usage_events_tenant_created_at", table_name="usage_events")
    op.drop_table("usage_events")
