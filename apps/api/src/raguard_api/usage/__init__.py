"""Usage metering domain: the ``usage_events`` model, kind allowlist, and writer (S11)."""

from raguard_api.usage.models import UsageEvent, UsageKind
from raguard_api.usage.service import record_chat_completion

__all__ = [
    "UsageEvent",
    "UsageKind",
    "record_chat_completion",
]
