"""Audit trail domain: the ``audit_events`` model, action allowlist, and writer (S1)."""

from raguard_api.audit.models import AuditAction, AuditEvent
from raguard_api.audit.service import record_audit_event

__all__ = [
    "AuditAction",
    "AuditEvent",
    "record_audit_event",
]
