"""Protected /api/org administration routes (task 3.7) and the audit read (S1).

Every route obtains authorization through the single fresh resolver, which
derives tenant identity exclusively from the verified cookie JWT; no route
accepts tenant identity from path, body, query, or headers. Targets outside
the caller's tenant are indistinguishable from missing targets (neutral 404),
members cannot escalate to admin operations (403), and capability updates
apply on the caller's next request (no permission cache).

Every privileged mutation here writes exactly one audit row through
``record_audit_event`` on the same session, before the mutation's commit: the
mutation and its audit record share one transaction, so neither survives
without the other. ``GET /api/org/audit`` is the readable side of that trail,
and ``GET /api/org/usage`` the readable side of the S11 metering writer.
"""

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from raguard_api.audit import AuditAction, AuditEvent, record_audit_event
from raguard_api.auth.passwords import hash_password
from raguard_api.authorization.capabilities import ALL_CAPABILITIES
from raguard_api.authorization.resolver import (
    AuthorizationResolver,
    create_scope_dependency,
)
from raguard_api.authorization.scope import AuthorizationScope
from raguard_api.errors import AuthorizationError, ConflictError, NotFoundError, ValidationError
from raguard_api.identity.models import Membership, Role, User
from raguard_api.org.errors import UnprocessableEntityError
from raguard_api.org.provisioning import canonical_email, parse_role_id, validate_password
from raguard_api.usage import UsageEvent, UsageKind

# Audit read bounds (S1): default 50, hard maximum 200, out of range is a 422.
AUDIT_LIMIT_DEFAULT = 50
AUDIT_LIMIT_MAX = 200
# Usage window bounds (S11): default 30 days, hard maximum 365, out of range is a 422.
USAGE_DAYS_DEFAULT = 30
USAGE_DAYS_MAX = 365
# Fixed, non-disclosing wording required by S2 for an already-registered address.
EMAIL_ALREADY_REGISTERED = "email already registered"


class UpdateRoleRequest(BaseModel):
    capabilities: list[str] = Field(min_length=1)


class UpdateMembershipRequest(BaseModel):
    role_id: uuid.UUID


class CreateUserRequest(BaseModel):
    """Provisioning payload; every field is validated by ``org.provisioning``.

    The fields default to empty strings on purpose: a missing or empty field
    must reach the semantic 422 checks the spec names, not the request
    validation handler, which answers 400 for a malformed body.
    """

    email: str = ""
    password: str = ""
    role_id: str = ""


def _public_audit_event(row: AuditEvent) -> dict:
    """Public audit envelope (S1): string ids, inert metadata, no tenant internals."""
    return {
        "id": str(row.id),
        "action": row.action,
        "actor_user_id": str(row.actor_user_id) if row.actor_user_id is not None else None,
        "target_type": row.target_type,
        "target_id": row.target_id,
        "metadata": dict(row.event_metadata or {}),
        "created_at": row.created_at.isoformat(),
    }


def create_org_router(*, session_factory: async_sessionmaker[AsyncSession]) -> APIRouter:
    resolver = AuthorizationResolver(session_factory=session_factory)
    GetScope = Annotated[AuthorizationScope, Depends(create_scope_dependency(resolver))]

    def require_capability(capability: str):
        """Dependency: allow only scopes holding the capability (403 otherwise)."""

        def _require(scope: GetScope) -> AuthorizationScope:
            if not scope.has_capability(capability):
                raise AuthorizationError("Insufficient permissions")
            return scope

        return _require

    router = APIRouter(prefix="/api/org", tags=["org"])

    async def _session() -> AsyncIterator[AsyncSession]:
        async with session_factory() as session:
            yield session

    @router.get("/users")
    async def list_users(
        scope: Annotated[AuthorizationScope, Depends(require_capability("users.manage"))],
        session: Annotated[AsyncSession, Depends(_session)],
    ) -> dict:
        rows = (
            await session.execute(
                select(User.id, User.email)
                .join(Membership, Membership.user_id == User.id)
                .where(Membership.tenant_id == scope.tenant_id)
                .order_by(User.email)
            )
        ).all()
        return {"users": [{"id": str(user_id), "email": email} for user_id, email in rows]}

    @router.get("/users/{user_id}")
    async def get_user(
        user_id: uuid.UUID,
        scope: Annotated[AuthorizationScope, Depends(require_capability("users.manage"))],
        session: Annotated[AsyncSession, Depends(_session)],
    ) -> dict:
        row = (
            await session.execute(
                select(User.id, User.email)
                .join(Membership, Membership.user_id == User.id)
                .where(Membership.tenant_id == scope.tenant_id, User.id == user_id)
            )
        ).first()
        if row is None:
            raise NotFoundError("User not found")
        return {"id": str(row.id), "email": row.email}

    @router.post("/users", status_code=201)
    async def create_user(
        payload: CreateUserRequest,
        scope: Annotated[AuthorizationScope, Depends(require_capability("users.manage"))],
        session: Annotated[AsyncSession, Depends(_session)],
    ) -> dict:
        """Provision a user and a membership in the caller's tenant (S2).

        Payload checks run before any lookup so a malformed body is a 422 and
        never leaks whether an address or role exists. The role is then
        resolved inside the caller's tenant (a foreign or unknown role is the
        same neutral 404), and the address conflict is a 409 with the fixed
        message. The password is stored with the login hasher and never
        returned. The user, its membership, and the ``user.created`` audit row
        commit together; a raced duplicate email surfaces as the same 409 from
        the unique constraint rather than a 500.
        """
        email = canonical_email(payload.email)
        password = validate_password(payload.password)
        role_id = parse_role_id(payload.role_id)
        role = (
            await session.execute(
                select(Role.id).where(Role.id == role_id, Role.tenant_id == scope.tenant_id)
            )
        ).scalar_one_or_none()
        if role is None:
            raise NotFoundError("Role not found")
        existing = (await session.execute(select(User.id).where(User.email == email))).first()
        if existing is not None:
            raise ConflictError(EMAIL_ALREADY_REGISTERED)
        user = User(email=email, password_hash=hash_password(password))
        try:
            session.add(user)
            await session.flush()
            session.add(Membership(tenant_id=scope.tenant_id, user_id=user.id, role_id=role_id))
            await record_audit_event(
                session,
                tenant_id=scope.tenant_id,
                actor_user_id=scope.user_id,
                action=AuditAction.user_created,
                target_type="user",
                target_id=user.id,
            )
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            raise ConflictError(EMAIL_ALREADY_REGISTERED) from exc
        return {"id": str(user.id), "email": user.email}

    @router.get("/audit")
    async def list_audit_events(
        scope: Annotated[AuthorizationScope, Depends(require_capability("org.settings.manage"))],
        session: Annotated[AsyncSession, Depends(_session)],
        limit: int = AUDIT_LIMIT_DEFAULT,
    ) -> dict:
        """The caller's tenant events, newest first, bounded by ``limit`` (S1).

        The tenant predicate is composed from the verified scope, so another
        tenant's rows are not merely filtered out of the page: they are never
        in the query. ``created_at`` alone can tie, so the id breaks the tie
        and the ordering stays deterministic.
        """
        if not 1 <= limit <= AUDIT_LIMIT_MAX:
            raise UnprocessableEntityError(f"limit must be between 1 and {AUDIT_LIMIT_MAX}")
        rows = (
            (
                await session.execute(
                    select(AuditEvent)
                    .where(AuditEvent.tenant_id == scope.tenant_id)
                    .order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc())
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )
        return {"events": [_public_audit_event(row) for row in rows]}

    @router.get("/usage")
    async def get_usage(
        scope: Annotated[AuthorizationScope, Depends(require_capability("org.settings.manage"))],
        session: Annotated[AsyncSession, Depends(_session)],
        days: int = USAGE_DAYS_DEFAULT,
    ) -> dict:
        """The caller's tenant token totals over the last ``days`` (S11).

        The tenant predicate comes from the verified scope, so another tenant's
        rows are never in the aggregate. ``created_at`` is compared against a
        cutoff computed once here, and the response carries that cutoff as
        ``since`` so the caller knows exactly which window the totals cover.
        """
        if not 1 <= days <= USAGE_DAYS_MAX:
            raise UnprocessableEntityError(f"days must be between 1 and {USAGE_DAYS_MAX}")
        since = datetime.now(UTC) - timedelta(days=days)
        requests, prompt_tokens, completion_tokens = (
            await session.execute(
                select(
                    func.count(UsageEvent.id),
                    func.coalesce(func.sum(UsageEvent.prompt_tokens), 0),
                    func.coalesce(func.sum(UsageEvent.completion_tokens), 0),
                ).where(
                    UsageEvent.tenant_id == scope.tenant_id,
                    UsageEvent.kind == UsageKind.chat_completion.value,
                    UsageEvent.created_at >= since,
                )
            )
        ).one()
        return {
            "since": since.isoformat(),
            "chat_completion": {
                "requests": requests,
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
            },
        }

    @router.get("/roles")
    async def list_roles(
        scope: Annotated[AuthorizationScope, Depends(require_capability("org.settings.manage"))],
        session: Annotated[AsyncSession, Depends(_session)],
    ) -> dict:
        rows = (
            await session.execute(
                select(Role.id, Role.name, Role.capabilities)
                .where(Role.tenant_id == scope.tenant_id)
                .order_by(Role.name)
            )
        ).all()
        return {
            "roles": [
                {"id": str(role_id), "name": name, "capabilities": list(capabilities)}
                for role_id, name, capabilities in rows
            ]
        }

    @router.patch("/roles/{role_id}")
    async def update_role(
        role_id: uuid.UUID,
        payload: UpdateRoleRequest,
        scope: Annotated[AuthorizationScope, Depends(require_capability("org.settings.manage"))],
        session: Annotated[AsyncSession, Depends(_session)],
    ) -> dict:
        role = (
            await session.execute(
                select(Role).where(Role.id == role_id, Role.tenant_id == scope.tenant_id)
            )
        ).scalar_one_or_none()
        if role is None:
            raise NotFoundError("Role not found")
        unknown = sorted(set(payload.capabilities) - set(ALL_CAPABILITIES))
        if unknown:
            raise ValidationError(f"Unknown capabilities: {', '.join(unknown)}")
        role.capabilities = payload.capabilities
        await record_audit_event(
            session,
            tenant_id=scope.tenant_id,
            actor_user_id=scope.user_id,
            action=AuditAction.user_capabilities_updated,
            target_type="role",
            target_id=role.id,
        )
        await session.commit()
        return {"id": str(role.id), "name": role.name, "capabilities": list(role.capabilities)}

    @router.get("/memberships")
    async def list_memberships(
        scope: Annotated[AuthorizationScope, Depends(require_capability("users.manage"))],
        session: Annotated[AsyncSession, Depends(_session)],
    ) -> dict:
        rows = (
            await session.execute(
                select(Membership.id, User.email, Role.name)
                .join(User, User.id == Membership.user_id)
                .join(
                    Role,
                    and_(Role.id == Membership.role_id, Role.tenant_id == Membership.tenant_id),
                )
                .where(Membership.tenant_id == scope.tenant_id)
                .order_by(User.email)
            )
        ).all()
        return {
            "memberships": [
                {"id": str(membership_id), "user_email": email, "role": role_name}
                for membership_id, email, role_name in rows
            ]
        }

    @router.patch("/memberships/{membership_id}")
    async def update_membership(
        membership_id: uuid.UUID,
        payload: UpdateMembershipRequest,
        scope: Annotated[AuthorizationScope, Depends(require_capability("users.manage"))],
        session: Annotated[AsyncSession, Depends(_session)],
    ) -> dict:
        membership = (
            await session.execute(
                select(Membership).where(
                    Membership.id == membership_id, Membership.tenant_id == scope.tenant_id
                )
            )
        ).scalar_one_or_none()
        if membership is None:
            raise NotFoundError("Membership not found")
        role = (
            await session.execute(
                select(Role.id).where(Role.id == payload.role_id, Role.tenant_id == scope.tenant_id)
            )
        ).scalar_one_or_none()
        if role is None:
            raise NotFoundError("Role not found")
        membership.role_id = payload.role_id
        await record_audit_event(
            session,
            tenant_id=scope.tenant_id,
            actor_user_id=scope.user_id,
            action=AuditAction.membership_role_updated,
            target_type="membership",
            target_id=membership.id,
        )
        await session.commit()
        return {"id": str(membership.id), "role_id": str(membership.role_id)}

    return router
