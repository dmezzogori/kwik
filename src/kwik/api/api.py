"""
Main API router configuration for the Kwik framework.

This module assembles kwik's built-in endpoint routers. ``build_api_router`` lets an
application leave out the built-in routes it overrides or withdraws, or keep only those
that it names; ``api_router`` is the complete set.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from fastapi import APIRouter

from .endpoints import (
    login_router,
    permissions_router,
    roles_router,
    users_router,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

# The routers of the built-in routes, in the order in which their routes are registered.
_BUILT_IN_ROUTERS: tuple[APIRouter, ...] = (
    login_router,
    users_router,
    roles_router,
    permissions_router,
)


def build_api_router(
    *, exclude: Iterable[tuple[str, str]] = (), only: Iterable[tuple[str, str]] | None = None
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

    Args:
        exclude: The pairs to leave out.
        only: The pairs to keep, in place of ``exclude``.

    Returns:
        A new router; kwik's own routers are not modified.

    Raises:
        ValueError: If a pair matches no route (a kwik upgrade renamed or moved it: fail
            at import instead of silently restoring an unguarded route, or dropping one), if it
            matches a route that also serves methods that are not named (the route would take
            those with it), or if both arguments are given.

    """
    if only is not None and (exclude := tuple(exclude)):
        msg = "pass exclude or only, not both"
        raise ValueError(msg)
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
                built.routes.append(route)
            matched |= hits
    missing = sorted(named - matched)
    if missing:
        msg = f"kwik has no built-in route for {missing}"
        raise ValueError(msg)
    return built


api_router = build_api_router()

__all__ = ["api_router", "build_api_router"]
