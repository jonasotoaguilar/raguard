"""422 for well-formed but unusable payloads (S1 audit ``limit``, S2 provisioning).

The global envelope handler dispatches on ``APIError`` subclasses by status
code, so this only declares the mapping: callers get the standard
``{error: {code, message}}`` body and, unlike the request-validation handler,
no input echo.
"""

from raguard_api.errors import APIError


class UnprocessableEntityError(APIError):
    """Semantically invalid request: 422 in the standard error envelope."""

    status_code = 422
    code = "invalid_request"
