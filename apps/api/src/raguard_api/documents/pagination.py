"""Bounded list pagination (S4): the shared ``limit``/``offset`` read contract.

``GET /api/documents``, ``GET /api/conversations`` and the messages of
``GET /api/conversations/{id}`` share one set of bounds: ``limit`` defaults to
100 and is capped at 500, ``offset`` defaults to 0 and must not be negative.

Two distinct failure shapes, both in the standard envelope: a value that is not
an integer never reaches this parser (FastAPI's request-validation handler
answers the application-wide 400 before the route runs), while an integer that
falls outside the accepted range is a semantic error and answers 422. The
bounds live in the documents domain because chat already depends on it, so both
list routers share one parser instead of duplicating the limits.
"""

from raguard_api.org.errors import UnprocessableEntityError

LIST_LIMIT_DEFAULT = 100
LIST_LIMIT_MAX = 500
LIST_OFFSET_DEFAULT = 0


def parse_list_bounds(limit: int | None, offset: int | None) -> tuple[int, int]:
    """Return the validated ``(limit, offset)`` pair for a list route."""
    resolved_limit = LIST_LIMIT_DEFAULT if limit is None else limit
    resolved_offset = LIST_OFFSET_DEFAULT if offset is None else offset
    if not 1 <= resolved_limit <= LIST_LIMIT_MAX:
        raise UnprocessableEntityError(f"limit must be between 1 and {LIST_LIMIT_MAX}")
    if resolved_offset < 0:
        raise UnprocessableEntityError("offset must be greater than or equal to 0")
    return resolved_limit, resolved_offset
