"""Unit tests: admin user provisioning input validation (S2).

The payload checks are pure, so the 422 contract (invalid email, password
shorter than the minimum already enforced by ``raguard-bootstrap``, unusable
``role_id``) is verified without a database. Route-level behavior lives in
``apps/api/tests/integration/test_org_users_api.py``.
"""

import uuid

import pytest
from raguard_api.errors import APIError
from raguard_api.identity.bootstrap import MIN_ADMIN_PASSWORD_LENGTH
from raguard_api.org.errors import UnprocessableEntityError
from raguard_api.org.provisioning import canonical_email, parse_role_id, validate_password

pytestmark = pytest.mark.unit


def test_unprocessable_error_maps_to_422_in_the_standard_envelope():
    error = UnprocessableEntityError("bad payload")
    assert isinstance(error, APIError)
    assert error.status_code == 422
    assert error.code == "invalid_request"


def test_canonical_email_matches_the_login_lookup_form():
    assert canonical_email("  New.User@Example.COM ") == "new.user@example.com"
    assert canonical_email("admin@example.com") == "admin@example.com"


@pytest.mark.parametrize(
    "raw",
    ["", "   ", "no-at-sign", "a@b", "a b@example.com", "@example.com", "a@", "a@.com"],
)
def test_invalid_email_is_rejected(raw):
    with pytest.raises(UnprocessableEntityError):
        canonical_email(raw)


def test_password_minimum_is_the_bootstrap_minimum():
    assert MIN_ADMIN_PASSWORD_LENGTH == 12
    assert validate_password("x" * MIN_ADMIN_PASSWORD_LENGTH) == "x" * MIN_ADMIN_PASSWORD_LENGTH

    with pytest.raises(UnprocessableEntityError) as excinfo:
        validate_password("x" * (MIN_ADMIN_PASSWORD_LENGTH - 1))
    assert str(MIN_ADMIN_PASSWORD_LENGTH) in excinfo.value.message


def test_password_is_never_trimmed_or_transformed():
    assert validate_password(" pass with spaces ") == " pass with spaces "


def test_role_id_accepts_a_uuid_string_or_a_uuid():
    expected = uuid.uuid4()
    assert parse_role_id(str(expected)) == expected
    assert parse_role_id(expected) == expected


@pytest.mark.parametrize("raw", ["", "not-a-uuid", "1234", "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaaa"])
def test_unusable_role_id_is_rejected(raw):
    with pytest.raises(UnprocessableEntityError):
        parse_role_id(raw)
