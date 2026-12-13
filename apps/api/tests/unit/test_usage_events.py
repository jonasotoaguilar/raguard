"""Unit tests: usage vocabulary, ORM metadata, the writer, and provider usage (S11).

The ``chat_completion`` kind vocabulary, the ``usage_events`` column contract
declared by the ORM, the writer's transaction discipline, and the token counts
the provider adapters report are all inspected without a database. The matching
PostgreSQL behavior lives in ``apps/api/tests/integration/test_usage_api.py``.
"""

import types
import uuid

import pytest
from raguard_api.chat.contracts import (
    Completion,
    CompletionPrompt,
    CompletionUsage,
    FakeCompleter,
)
from raguard_api.chat.providers.ollama import OllamaCompleter
from raguard_api.chat.providers.openai import OpenAICompleter
from raguard_api.db import Base
from raguard_api.usage import UsageEvent, UsageKind, record_chat_completion
from sqlalchemy import CheckConstraint, DateTime, Integer

pytestmark = pytest.mark.unit

# Exactly the kinds S11 closes the vocabulary to.
EXPECTED_KINDS = {"chat_completion"}


class _RecordingSession:
    """Session double: records ``add``/``flush`` and refuses transaction control.

    The writer must never commit, roll back, close, or open its own session —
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
        raise AssertionError("the usage writer must not commit")

    def rollback(self) -> None:
        raise AssertionError("the usage writer must not roll back")

    def close(self) -> None:
        raise AssertionError("the usage writer must not close the caller's session")


class _ResponsesAPI:
    def __init__(self, response):
        self.response = response

    def create(self, **kwargs):
        return self.response


class _OpenAIClient:
    def __init__(self, response):
        self.responses = _ResponsesAPI(response)


class _FakeHTTPResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


class _OllamaClient:
    def __init__(self, payload):
        self._payload = payload

    def post(self, path, *, json):
        return _FakeHTTPResponse(self._payload)


def _prompt() -> CompletionPrompt:
    return CompletionPrompt(system_prompt="sys", user_prompt="usr")


@pytest.fixture(scope="module")
def usage_table():
    """The ORM-declared ``usage_events`` table."""
    return Base.metadata.tables["usage_events"]


def test_kind_vocabulary_is_the_closed_s11_set():
    assert {kind.value for kind in UsageKind} == EXPECTED_KINDS


def test_table_registers_the_s11_columns(usage_table):
    assert set(usage_table.columns.keys()) == {
        "id",
        "tenant_id",
        "kind",
        "model",
        "prompt_tokens",
        "completion_tokens",
        "created_at",
    }


def test_only_model_is_nullable(usage_table):
    nullable = {column.name for column in usage_table.columns if column.nullable}
    assert nullable == {"model"}


def test_token_counts_are_non_null_integers_defaulting_to_zero(usage_table):
    for name in ("prompt_tokens", "completion_tokens"):
        column = usage_table.c[name]
        assert isinstance(column.type, Integer)
        assert column.nullable is False
        assert column.server_default is not None


def test_created_at_is_timezone_aware_with_a_server_default(usage_table):
    column = usage_table.c.created_at
    assert isinstance(column.type, DateTime)
    assert column.type.timezone is True
    assert column.server_default is not None


def test_kind_check_constraint_covers_the_allowlist(usage_table):
    constraints = {constraint.name: constraint for constraint in usage_table.constraints}
    constraint = constraints["ck_usage_events_kind"]
    assert isinstance(constraint, CheckConstraint)
    rendered = str(constraint.sqltext)
    for kind in EXPECTED_KINDS:
        assert kind in rendered


def test_tenant_leading_index_supports_windowed_reads(usage_table):
    indexes = {
        index.name: [column.name for column in index.columns] for index in usage_table.indexes
    }
    assert indexes["ix_usage_events_tenant_created_at"] == ["tenant_id", "created_at"]


async def test_writer_appends_one_row_on_the_callers_session():
    session = _RecordingSession()
    tenant_id = uuid.uuid4()

    event = await record_chat_completion(
        session,
        tenant_id=tenant_id,
        model="gpt-4o-mini",
        prompt_tokens=1234,
        completion_tokens=56,
    )

    assert session.added == [event]
    assert session.flushes == 1
    assert isinstance(event, UsageEvent)
    assert event.tenant_id == tenant_id
    assert event.kind == UsageKind.chat_completion.value
    assert event.model == "gpt-4o-mini"
    assert event.prompt_tokens == 1234
    assert event.completion_tokens == 56


async def test_writer_records_zeros_when_the_provider_reported_no_usage():
    session = _RecordingSession()

    event = await record_chat_completion(session, tenant_id=uuid.uuid4())

    assert event.model is None
    assert event.prompt_tokens == 0
    assert event.completion_tokens == 0


def test_a_completer_without_usage_data_reports_no_usage():
    completion = FakeCompleter("answer text").complete(_prompt())

    assert completion == "answer text"
    assert completion.usage is None


def test_openai_adapter_reports_the_provider_token_counts():
    response = types.SimpleNamespace(
        output_text="grounded",
        usage=types.SimpleNamespace(input_tokens=1234, output_tokens=56),
    )

    completion = OpenAICompleter(
        api_key="sk-test",
        model="gpt-4o-mini",
        max_output_tokens=500,
        timeout_seconds=30.0,
        retries=0,
        client=_OpenAIClient(response),
    ).complete(_prompt())

    assert completion == "grounded"
    assert completion.usage == CompletionUsage(
        model="gpt-4o-mini", prompt_tokens=1234, completion_tokens=56
    )


def test_openai_adapter_without_usage_reports_zeros():
    response = types.SimpleNamespace(output_text="grounded")

    completion = OpenAICompleter(
        api_key="sk-test",
        model="gpt-4o-mini",
        max_output_tokens=500,
        timeout_seconds=30.0,
        retries=0,
        client=_OpenAIClient(response),
    ).complete(_prompt())

    assert completion == "grounded"
    assert completion.usage == CompletionUsage(
        model="gpt-4o-mini", prompt_tokens=0, completion_tokens=0
    )


def test_ollama_adapter_reports_the_provider_token_counts():
    payload = {
        "model": "qwen3:1.7b",
        "message": {"role": "assistant", "content": "grounded"},
        "prompt_eval_count": 812,
        "eval_count": 40,
    }

    completion = OllamaCompleter(
        base_url="http://127.0.0.1:11434",
        model="qwen3:1.7b",
        max_output_tokens=500,
        timeout_seconds=30.0,
        retries=0,
        client=_OllamaClient(payload),
    ).complete(_prompt())

    assert completion == "grounded"
    assert completion.usage == CompletionUsage(
        model="qwen3:1.7b", prompt_tokens=812, completion_tokens=40
    )


def test_completion_carries_usage_without_changing_its_text():
    completion = Completion("answer text", usage=CompletionUsage(model="m", prompt_tokens=1))

    assert completion == "answer text"
    assert isinstance(completion, str)
    assert completion.usage.completion_tokens == 0
