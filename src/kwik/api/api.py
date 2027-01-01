"""
Main API router configuration for the Kwik framework.

This module assembles kwik's built-in endpoint routers. ``build_api_router`` lets an
application leave out the built-in routes it overrides or withdraws, or keep only those
that it names; ``api_router`` is the complete set.
"""

from typing import TYPE_CHECKING, cast

from fastapi import APIRouter

from ._schemas import schemas_to_swap, with_schemas
from .endpoints import (
    login_router,
    permissions_router,
    roles_router,
    users_router,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

    from fastapi.routing import APIRoute

    from ._schemas import PermissionSchemas, RoleSchemas, UserSchemas

# The routers of the built-in routes, in the order in which their routes are registered.
_BUILT_IN_ROUTERS: tuple[APIRouter, ...] = (
    login_router,
    users_router,
    roles_router,
    permissions_router,
)


def build_api_router(
    *,
    exclude: Iterable[tuple[str, str]] = (),
    only: Iterable[tuple[str, str]] | None = None,
    user_schemas: UserSchemas | None = None,
    role_schemas: RoleSchemas | None = None,
    permission_schemas: PermissionSchemas | None = None,
) -> APIRouter:
    """
    Return kwik's built-in routes as one router: all of them, or without some, or only some.

    Routes are named by ``(METHOD, path)`` pairs. Paths are the routers' full paths
    (``"/roles/{role_id}/users"``); methods are matched case-insensitively.

    An application that overrides a built-in route registers its own handler first and
    excludes kwik's, so it serves one handler per pair and OpenAPI documents the one that
    runs. Without the exclusion, dispatch reaches the first handler but OpenAPI documents
    the second.

    An application that keeps only a few routes names those as ``only``. A route that a later
    kwik adds is then not served until the application names it, where ``exclude`` would let
    it through.

    Route objects move across untouched, so the routes that stay keep their response
    models, dependencies (authentication, permission gates) and OpenAPI metadata.

    With schemas of the application the routes take and show its columns. Each route is then
    made again with these schemas and is otherwise the same. This looks at the classes for
    kwik's tables and at ``crud_users``, ``crud_roles`` or ``crud_permissions``, so call it
    after all models are imported, and after ``use_crud_users`` and the others.

    Args:
        exclude: The pairs to leave out.
        only: The pairs to keep, in place of ``exclude``.
        user_schemas: The schemas of users, in the place of kwik's.
        role_schemas: The schemas of roles.
        permission_schemas: The schemas of permissions.

    Returns:
        A new router; kwik's own routers are not modified.

    Raises:
        ValueError: If a pair matches no route (a kwik upgrade renamed or moved it: fail
            at import instead of silently restoring an unguarded route, or dropping one), if it
            matches a route that also serves methods that are not named (the route would take
            those with it), or if both arguments are given. Also if a schema that writes could
            write something else than the columns that it declares, or if a profile shows the
            hash of a password; the text says what to write.
        TypeError: If a schema is not derived from kwik's of its place.

    """
    if only is not None and (exclude := tuple(exclude)):
        msg = "pass exclude or only, not both"
        raise ValueError(msg)
    swap = schemas_to_swap(user_schemas, role_schemas, permission_schemas)
    named = {(method.upper(), path) for method, path in (exclude if only is None else only)}
    built = APIRouter()
    matched: set[tuple[str, str]] = set()
    for router in _BUILT_IN_ROUTERS:
        for route in router.routes:
            path = getattr(route, "path", None)
            pairs = {(method, path) for method in getattr(route, "methods", None) or ()}
            hits = pairs & named
            if hits and hits != pairs:
                others = sorted(method for method, _ in pairs - hits)
                chosen = sorted(method for method, _ in hits)
                what = "excluding" if only is None else "keeping only"
                effect = "withdraw" if only is None else "serve"
                msg = f"kwik route {path} also serves {others}; {what} {chosen} would {effect} them too"
                raise ValueError(msg)
            if bool(hits) is (only is not None):
                built.routes.append(route if swap is None else with_schemas(cast("APIRoute", route), swap))
            matched |= hits
    missing = sorted(named - matched)
    if missing:
        msg = f"kwik has no built-in route for {missing}"
        raise ValueError(msg)
    return built


api_router = build_api_router()

__all__ = ["api_router", "build_api_router"]
