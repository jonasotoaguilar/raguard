"""Enforce the append-only tables in the database (S1, S11).

Revision ID: 0009
Revises: 0008

``0007_audit_events`` and ``0008_usage_events`` both describe their tables as
append-only, but only the absence of an API path kept them that way: a direct
``UPDATE``, ``DELETE`` or ``TRUNCATE`` succeeded. This migration moves the
guarantee into the database for both tables, so no future route, script, ORM
call or operator session can rewrite or erase a recorded row.

Per table:

- One PL/pgSQL function raising an exception whose message names the table, so
  a rejected statement is self-explanatory in the server log.
- One statement-level ``BEFORE`` trigger for ``UPDATE OR DELETE OR TRUNCATE``.
  Statement-level is deliberate: ``FOR EACH ROW`` would only fire on matched
  rows, so a statement matching nothing (or any ``DELETE`` on a table that
  happens to be empty) would silently succeed. A statement-level trigger
  rejects the statement itself, matching rows or not. ``TRUNCATE`` can only be
  a statement-level trigger, which is why it shares this one.

``INSERT`` is untouched: writing rows is the only operation these tables allow.
Downgrade drops each trigger before the function it calls, and leaves the
tables (and their rows) exactly as ``0007`` and ``0008`` created them.
"""

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | tuple[str, ...] | None = None
depends_on: str | tuple[str, ...] | None = None

APPEND_ONLY_TABLES: tuple[str, ...] = ("audit_events", "usage_events")


def _function(table: str) -> str:
    return f"{table}_append_only"


def _trigger(table: str) -> str:
    return f"trg_{table}_append_only"


def _create_function_sql(table: str) -> str:
    return f"""CREATE OR REPLACE FUNCTION {_function(table)}() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION '{table} is append-only: % is not allowed', TG_OP;
END;
$$;"""


# Statement-level, not FOR EACH ROW: the statement is refused even when it
# matches no row, so an empty-table DELETE cannot pass unnoticed.
def _create_trigger_sql(table: str) -> str:
    return f"""CREATE TRIGGER {_trigger(table)}
BEFORE UPDATE OR DELETE OR TRUNCATE ON {table}
FOR EACH STATEMENT EXECUTE FUNCTION {_function(table)}();"""


def upgrade() -> None:
    for table in APPEND_ONLY_TABLES:
        op.execute(_create_function_sql(table))
        op.execute(_create_trigger_sql(table))


def downgrade() -> None:
    for table in APPEND_ONLY_TABLES:
        op.execute(f"DROP TRIGGER IF EXISTS {_trigger(table)} ON {table}")
        op.execute(f"DROP FUNCTION IF EXISTS {_function(table)}()")
