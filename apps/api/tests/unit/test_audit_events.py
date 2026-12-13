"""Unit tests: audit vocabulary, ORM metadata, and the in-transaction helper (S1).

The closed dotted-name allowlist, the ``audit_events`` column contract declared
by the ORM, and the helper's transaction discipline are all inspected without a
database. The matching PostgreSQL behavior lives in
``apps/api/tests/integration/test_audit_api.py``.
"""

import uuid

import pytest
from raguard_api.audit import AuditAction, AuditEvent, record_audit_event
from raguard_api.db import Base
from sqlalchemy import CheckConstraint, DateTime
from sqlalchemy.dialects.postgresql import JSONB

pytestmark = pytest.mark.unit

# Exactly the dotted names S1 closes the vocabulary to.
EXPECTED_ACTIONS = {
    "user.created",
    "user.capabilities_updated",
    "membership.role_updated",
    "document.visibility_updated",
    "document.grant_created",
    "document.grant_deleted",
    "document.deleted",
    "auth.login_succeeded",
}


class _RecordingSession:
    """Session double: records ``add``/``flush`` and refuses transaction control.

    The helper must never commit, roll back, close, or open its own session —
    the calling route owns the transaction — so any such call fails the test.
    """

    def __init__(self) -> None:
        self.added: list[object] = []
        self.flushes = 0

    def add(self, instance: object) -> None:
        self.added.append(instance)

    async def flush(self) -> None:
        self.flushes += 1

    def commit(self) -> None:
        raise AssertionError("the audit helper must not commit")

    def rollback(self) -> None:
        raise AssertionError("the audit helper must not roll back")

    def close(self) -> None:
        raise AssertionError("the audit helper must not close the caller's session")


@pytest.fixture(scope="module")
def audit_table():
    """The ORM-declared ``audit_events`` table."""
    return Base.metadata.tables["audit_events"]


def test_action_allowlist_is_the_closed_s1_set():
    assert {action.value for action in AuditAction} == EXPECTED_ACTIONS


def test_every_action_is_a_dotted_name():
    for action in AuditAction:
        assert action.value.count(".") == 1, action.value
        assert action.value == action.value.strip().lower()


def test_table_registers_the_s1_columns(audit_table):
    assert set(audit_table.columns.keys()) == {
        "id",
        "tenant_id",
        "actor_user_id",
        "action",
        "target_type",
        "target_id",
        "metadata",
        "created_at",
    }


def test_only_actor_and_target_id_are_nullable(audit_table):
    nullable = {column.name for column in audit_table.columns if column.nullable}
    assert nullable == {"actor_user_id", "target_id"}


def test_metadata_is_a_jsonb_object_defaulting_to_an_empty_object(audit_table):
    column = audit_table.c.metadata
    assert isinstance(column.type, JSONB)
    assert column.server_default is not None


def test_created_at_is_timezone_aware_with_a_server_default(audit_table):
    column = audit_table.c.created_at
    assert isinstance(column.type, DateTime)
    assert column.type.timezone is True
    assert column.server_default is not None


def test_action_check_constraint_covers_the_allowlist(audit_table):
    constraints = {constraint.name: constraint for constraint in audit_table.constraints}
    constraint = constraints["ck_audit_events_action"]
    assert isinstance(constraint, CheckConstraint)
    rendered = str(constraint.sqltext)
    for action in EXPECTED_ACTIONS:
        assert action in rendered


def test_tenant_leading_index_supports_newest_first_reads(audit_table):
    indexes = {
        index.name: [column.name for column in index.columns] for index in audit_table.indexes
    }
    assert indexes["ix_audit_events_tenant_created_at"] == ["tenant_id", "created_at"]


async def test_helper_enqueues_one_row_on_the_callers_session():
    session = _RecordingSession()
    tenant_id = uuid.uuid4()
    actor_id = uuid.uuid4()
    target_id = uuid.uuid4()

    event = await record_audit_event(
        session,
        tenant_id=tenant_id,
        actor_user_id=actor_id,
        action=AuditAction.user_created,
        target_type="user",
        target_id=target_id,
    )

    assert session.added == [event]
    assert session.flushes == 1
    assert isinstance(event, AuditEvent)
    assert event.tenant_id == tenant_id
    assert event.actor_user_id == actor_id
    assert event.action == "user.created"
    assert event.target_type == "user"
    assert event.target_id == str(target_id)
    assert event.event_metadata == {}


async def test_helper_keeps_an_explicit_metadata_mapping():
    session = _RecordingSession()

    event = await record_audit_event(
        session,
        tenant_id=uuid.uuid4(),
        actor_user_id=None,
        action=AuditAction.document_deleted,
        target_type="document",
        metadata={"reason": "admin request"},
    )

    assert event.event_metadata == {"reason": "admin request"}
    assert event.target_id is None


async def test_helper_rejects_an_action_outside_the_allowlist():
    session = _RecordingSession()

    with pytest.raises(ValueError):
        await record_audit_event(
            session,
            tenant_id=uuid.uuid4(),
            actor_user_id=None,
            action="document.exfiltrated",
            target_type="document",
        )

    assert session.added == []
