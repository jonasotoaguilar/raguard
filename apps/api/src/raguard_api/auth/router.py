"""Auth session routes: login, refresh, logout (tasks 2.8, S7).

Canonical email lookup, password verification with vetted Argon2id, an
unambiguous membership (exactly one tenant) selected server-side, and a thin
JWT delivered only as an HttpOnly cookie. Wrong email and wrong password are
indistinguishable; foreign Origins are rejected; no credentials or hashes are
ever logged or returned. A successful login writes one ``auth_login_succeeded``
audit row (S1) in the same transaction as the optional password rehash: the
row records the actor and tenant only, never the credential.

S7 adds the rest of the session lifecycle. ``/refresh`` re-issues a token
through the same minting path for a still-valid, non-revoked session, and
``/logout`` records the presented token's ``jti`` until that token would have
expired; both endpoints are authenticated through the shared identity
dependency, so a revoked token can never refresh or log out again. Repeated
failed logins for one account are counted — existing and unknown addresses
alike — and the full lockout window answers with the existing rate-limit
envelope and ``Retry-After``, before any user lookup runs, so the lock can never
become an account-existence oracle.
"""

import uuid
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from raguard_api.audit import AuditAction, record_audit_event
from raguard_api.auth.dependencies import (
    get_login_throttle,
    get_token_claims,
    get_token_revocation_store,
)
from raguard_api.auth.jwt import TokenClaims, create_access_token
from raguard_api.auth.passwords import hash_password, needs_rehash, verify_password
from raguard_api.auth.session_state import LoginThrottleProtocol, RevocationStore
from raguard_api.config import Settings
from raguard_api.errors import AuthenticationError, AuthorizationError, RateLimitError
from raguard_api.identity.models import Membership, User

GENERIC_AUTH_MESSAGE = "Invalid email or password"
# Login has no target object; the audited action is the session it opens.
LOGIN_AUDIT_TARGET_TYPE = "session"


class LoginRequest(BaseModel):
    email: str = Field(min_length=1)
    password: str = Field(min_length=1)


def create_auth_router(
    *, settings: Settings, session_factory: async_sessionmaker[AsyncSession]
) -> APIRouter:
    router = APIRouter(prefix="/api/auth", tags=["auth"])

    async def _session() -> AsyncIterator[AsyncSession]:
        async with session_factory() as session:
            yield session

    @router.post("/login")
    async def login(
        payload: LoginRequest,
        request: Request,
        response: Response,
        session: Annotated[AsyncSession, Depends(_session)],
        throttle: Annotated[LoginThrottleProtocol, Depends(get_login_throttle)],
    ) -> dict:
        _reject_foreign_origin(request, settings)
        email = payload.email.strip().lower()
        lockout = await throttle.check(account=email)
        if lockout.locked:
            # Decided before any user lookup, so a locked account is refused
            # with identical status, body and header whether it exists or not.
            raise RateLimitError(retry_after_seconds=lockout.retry_after_seconds)
        user = (await session.execute(select(User).where(User.email == email))).scalar_one_or_none()
        if user is None or not verify_password(payload.password, user.password_hash):
            await throttle.record_failure(account=email)
            raise AuthenticationError(GENERIC_AUTH_MESSAGE)
        tenant_id = await _unambiguous_tenant(session, user.id)
        if tenant_id is None:
            await throttle.record_failure(account=email)
            raise AuthenticationError(GENERIC_AUTH_MESSAGE)
        if needs_rehash(user.password_hash):
            user.password_hash = hash_password(payload.password)
        await record_audit_event(
            session,
            tenant_id=tenant_id,
            actor_user_id=user.id,
            action=AuditAction.auth_login_succeeded,
            target_type=LOGIN_AUDIT_TARGET_TYPE,
        )
        await session.commit()
        await throttle.clear(account=email)
        _set_session_cookie(
            response,
            create_access_token(user_id=user.id, tenant_id=tenant_id, settings=settings),
            settings,
        )
        return {"message": "ok"}

    @router.post("/refresh")
    async def refresh(
        request: Request,
        response: Response,
        claims: Annotated[TokenClaims, Depends(get_token_claims)],
    ) -> dict:
        """Re-issue a session token for a still-valid, non-revoked session (S7).

        The old token stays valid until its own expiry; the new one carries the
        same DB-derived identity claims through the same minting path as login.
        """
        _reject_foreign_origin(request, settings)
        _set_session_cookie(
            response,
            create_access_token(user_id=claims.sub, tenant_id=claims.tid, settings=settings),
            settings,
        )
        return {"message": "ok"}

    @router.post("/logout")
    async def logout(
        request: Request,
        claims: Annotated[TokenClaims, Depends(get_token_claims)],
        revocation: Annotated[RevocationStore, Depends(get_token_revocation_store)],
    ) -> dict:
        """Revoke the presented token for its remaining lifetime (S7).

        A second logout presents an already-revoked token, which the shared
        dependency refuses as any other unusable session.
        """
        _reject_foreign_origin(request, settings)
        await revocation.revoke(jti=claims.jti, expires_at=claims.exp)
        return {"message": "ok"}

    return router


async def _unambiguous_tenant(session: AsyncSession, user_id: uuid.UUID) -> uuid.UUID | None:
    tenant_ids = (
        (await session.execute(select(Membership.tenant_id).where(Membership.user_id == user_id)))
        .scalars()
        .all()
    )
    return tenant_ids[0] if len(tenant_ids) == 1 else None


def _set_session_cookie(response: Response, token: str, settings: Settings) -> None:
    response.set_cookie(
        settings.session_cookie_name,
        token,
        max_age=settings.jwt_expiry_minutes * 60,
        path=settings.session_cookie_path,
        httponly=True,
        secure=settings.session_cookie_secure,
        samesite=settings.session_cookie_samesite,
    )


def _reject_foreign_origin(request: Request, settings: Settings) -> None:
    origin = request.headers.get("origin")
    if origin is not None and origin not in settings.allowed_origins:
        raise AuthorizationError("Origin not allowed")
