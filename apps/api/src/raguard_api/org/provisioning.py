"""Pure payload validation for admin user provisioning (S2).

Kept separate from the route so the 422 contract is unit-testable: the email is
canonicalized exactly like the login lookup (trim + lowercase, so a created
user can log in immediately), the password minimum is the one already enforced
by ``raguard-bootstrap`` rather than a second, divergent rule, and an unusable
``role_id`` is a payload error rather than a 404 for a role nobody named.
"""

import re
import uuid

from raguard_api.identity.bootstrap import MIN_ADMIN_PASSWORD_LENGTH
from raguard_api.org.errors import UnprocessableEntityError

# Local part, "@", dotted domain: enough to reject obviously malformed input
# without pulling in a deliverability dependency. The database remains the
# authority on uniqueness.
_EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def canonical_email(raw: str) -> str:
    """Trim and lowercase like the login lookup; reject a malformed address (422)."""
    email = raw.strip().lower()
    if not _EMAIL_PATTERN.match(email):
        raise UnprocessableEntityError("invalid email")
    return email


def validate_password(raw: str) -> str:
    """Require the bootstrap minimum; the value itself is never trimmed (422)."""
    if len(raw) < MIN_ADMIN_PASSWORD_LENGTH:
        raise UnprocessableEntityError(
            f"password must be at least {MIN_ADMIN_PASSWORD_LENGTH} characters"
        )
    return raw


def parse_role_id(raw: str | uuid.UUID) -> uuid.UUID:
    """Parse the requested role id; a non-UUID value is a payload error (422)."""
    if isinstance(raw, uuid.UUID):
        return raw
    try:
        return uuid.UUID(str(raw).strip())
    except (AttributeError, TypeError, ValueError) as exc:
        raise UnprocessableEntityError("invalid role_id") from exc
