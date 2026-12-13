"""Authentication dependency: verified token, tenant only from ``tid`` (task 2.7).

Protected routes depend on this to resolve identity. The token must arrive via
the session cookie; no tenant or identity value is ever accepted from body,
query, path, or headers.

S7 adds the revocation check here, at the single point every authenticated
request passes through: a token revoked by ``POST /api/auth/logout`` is refused
everywhere at once, with no per-route wiring to forget.
"""

from typing import Annotated

from fastapi import Depends, Request

from raguard_api.auth.jwt import InvalidToken, TokenClaims, decode_access_token
from raguard_api.auth.session_state import (
    LoginThrottleProtocol,
    RevocationStore,
    build_login_throttle,
    build_token_revocation_store,
)
from raguard_api.config import Settings, get_settings
from raguard_api.errors import AuthenticationError


def get_token_revocation_store(
    request: Request, settings: Annotated[Settings, Depends(get_settings)]
) -> RevocationStore:
    """The revocation store, created once per app and kept on ``app.state``.

    Read per request so a test (or an embedding app) can inject a double after
    factory composition, mirroring how ``rate_limiter`` is held on ``app.state``.
    """
    store = getattr(request.app.state, "token_revocation", None)
    if store is None:
        store = build_token_revocation_store(settings)
        request.app.state.token_revocation = store
    return store


def get_login_throttle(
    request: Request, settings: Annotated[Settings, Depends(get_settings)]
) -> LoginThrottleProtocol:
    """The per-account failed-login counter, created once per app."""
    throttle = getattr(request.app.state, "login_throttle", None)
    if throttle is None:
        throttle = build_login_throttle(settings)
        request.app.state.login_throttle = throttle
    return throttle


async def get_token_claims(
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
    revocation: Annotated[RevocationStore, Depends(get_token_revocation_store)],
) -> TokenClaims:
    token = request.cookies.get(settings.session_cookie_name)
    if token is None:
        raise AuthenticationError("Authentication required")
    try:
        claims = decode_access_token(token, settings)
    except InvalidToken as exc:
        raise AuthenticationError("Invalid or expired session") from exc
    if await revocation.is_revoked(jti=claims.jti):
        # Deliberately the same message as any other unusable token: a caller
        # is never told that its token was valid until it was revoked.
        raise AuthenticationError("Invalid or expired session")
    return claims
