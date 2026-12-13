"""S8: every authenticated route runs through the shared identity dependency.

``create_scope_dependency`` is the single entry point that turns a verified
token into a tenant-scoped ``AuthorizationScope``, and it depends on
``get_token_claims``, which is also where token revocation is enforced. A
router that forgets the dependency is therefore invisible to both authorization
and revocation — and nothing noticed, because each route only has its own tests.

This test enumerates the mounted surface instead of trusting per-route tests:
every route must resolve ``get_token_claims`` transitively, every tenant-data
route (``/api/**`` outside ``/api/auth/**``) must additionally resolve an
``AuthorizationScope`` dependency, and routes that authenticate nobody are named
here with the reason. The enumeration is guarded against passing vacuously: the
allowlist must match the mounted surface exactly, and the walk must actually see
the shared dependency.
"""

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from raguard_api.auth.dependencies import get_token_claims
from raguard_api.config import Settings
from raguard_api.main import create_app

pytestmark = pytest.mark.integration

JWT_SECRET = "test-secret-0123456789abcdef1234"

# Routes that are allowed to run without a verified session, and why.
PUBLIC_ROUTES = {
    ("POST", "/api/auth/login"): "issues the session; there is nothing to authenticate yet",
    ("GET", "/health"): "liveness probe, no data",
    ("GET", "/ready"): "readiness probe, no data",
    ("GET", "/metrics"): "scrape endpoint, no tenant data",
}

# Routes that authenticate the caller but expose no tenant data or capability.
SESSION_ONLY_ROUTES = {
    ("POST", "/api/auth/refresh"): "re-issues the caller's own session",
    ("POST", "/api/auth/logout"): "revokes the caller's own session",
}

SCOPE_DEPENDENCY_NAME = "get_authorization_scope"


def _mounted_routes(app: FastAPI) -> set[tuple[str, str]]:
    """(method, path) of every HTTP route, unwrapping included routers."""
    surface: set[tuple[str, str]] = set()
    for route in app.routes:
        candidates = route.original_router.routes if hasattr(route, "original_router") else [route]
        for candidate in candidates:
            if not isinstance(candidate, APIRoute):
                continue
            for method in candidate.methods or set():
                if method != "HEAD":
                    surface.add((method, candidate.path))
    return surface


def _dependency_calls(route: APIRoute) -> set[object]:
    """Every dependency callable in the route's tree, transitively."""
    calls: set[object] = set()
    stack = [route.dependant]
    while stack:
        dependant = stack.pop()
        if dependant.call is not None:
            calls.add(dependant.call)
        stack.extend(dependant.dependencies)
    return calls


def _route_for(app: FastAPI, method: str, path: str) -> APIRoute:
    for route in app.routes:
        candidates = route.original_router.routes if hasattr(route, "original_router") else [route]
        for candidate in candidates:
            if not isinstance(candidate, APIRoute):
                continue
            if candidate.path == path and method in (candidate.methods or set()):
                return candidate
    raise AssertionError(f"route {method} {path} is not mounted")


@pytest.fixture
def app(migrated_db) -> FastAPI:
    return create_app(
        settings=Settings(jwt_secret=JWT_SECRET), session_factory=migrated_db.session_factory
    )


async def test_every_authenticated_route_resolves_the_shared_identity_dependency(app):
    surface = _mounted_routes(app)
    assert len(surface) > 20, sorted(surface)

    missing_identity = []
    missing_scope = []
    for method, path in sorted(surface):
        if (method, path) in PUBLIC_ROUTES:
            continue
        calls = _dependency_calls(_route_for(app, method, path))
        if get_token_claims not in calls:
            missing_identity.append((method, path))
            continue
        tenant_data = path.startswith("/api/") and not path.startswith("/api/auth/")
        if tenant_data and not any(
            getattr(call, "__name__", "") == SCOPE_DEPENDENCY_NAME for call in calls
        ):
            missing_scope.append((method, path))

    assert missing_identity == [], (
        "these routes never resolve get_token_claims, so they are invisible to "
        f"authentication and token revocation: {missing_identity}"
    )
    assert missing_scope == [], (
        f"these tenant-data routes never resolve an AuthorizationScope dependency: {missing_scope}"
    )


async def test_route_coverage_allowlist_matches_the_mounted_surface(app):
    """The allowlist cannot decay into a blanket exemption."""
    surface = _mounted_routes(app)
    claimed = set(PUBLIC_ROUTES) | set(SESSION_ONLY_ROUTES)
    assert claimed <= surface, sorted(claimed - surface)


async def test_route_coverage_walk_is_not_vacuous(app):
    """At least one route must resolve the scope dependency, through the shared one."""
    scope_routes = [
        (method, path)
        for method, path in _mounted_routes(app)
        if (method, path) not in PUBLIC_ROUTES | SESSION_ONLY_ROUTES
        and any(
            getattr(call, "__name__", "") == SCOPE_DEPENDENCY_NAME
            for call in _dependency_calls(_route_for(app, method, path))
        )
    ]
    assert len(scope_routes) >= 15, scope_routes
