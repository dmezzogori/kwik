"""The routes of an application with their dependencies, and what these say about who may call a route."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Literal

from fastapi.routing import iter_route_contexts

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

    from fastapi import FastAPI
    from fastapi.dependencies.models import Dependant
    from fastapi.routing import RouteContext
    from starlette.routing import BaseRoute

_RULE_ATTRIBUTE: Final = "__kwik_access__"


@dataclass(frozen=True)
class AccessRule:
    """What the check of a gate asks of the caller."""

    requires: Literal["signed in", "all", "any", "own"]
    permissions: tuple[str, ...] = ()


def with_rule[Check: Callable[..., Any]](check: Check, rule: AccessRule) -> Check:
    """Return `check` with the rule that `rules_of` finds on it."""
    setattr(check, _RULE_ATTRIBUTE, rule)
    return check


def rules_of(dependant: Dependant) -> list[AccessRule]:
    """Return the rules of the gates among the dependencies of `dependant`, at any depth, in their order."""
    rules = (getattr(each.call, _RULE_ATTRIBUTE, None) for each in with_dependencies(dependant))
    # An object may have an answer for every attribute.
    return [rule for rule in rules if isinstance(rule, AccessRule)]


def with_dependencies(dependant: Dependant) -> Iterator[Dependant]:
    """Return `dependant` and, at any depth, the dependencies it needs."""
    yield dependant
    for dependency in dependant.dependencies:
        yield from with_dependencies(dependency)


def iter_all_routes(app: FastAPI) -> Iterator[tuple[str, RouteContext]]:
    """
    Return the routes of `app` with those of its routers, and of the routers and applications mounted in it.

    Each comes with its path, which begins with the paths of the mounts around it.
    The walk makes FastAPI resolve the included routes, which the first request would do otherwise.
    """
    yield from _iter_routes(app.routes, prefix="", around=())


def _iter_routes(
    routes: Sequence[BaseRoute], *, prefix: str, around: tuple[Sequence[BaseRoute], ...]
) -> Iterator[tuple[str, RouteContext]]:
    # An application may be mounted in itself.
    if any(routes is each for each in around):
        return
    for route in iter_route_contexts(routes):
        path = f"{prefix}{route.path or ''}"
        yield path, route
        mounted = getattr(route, "routes", None)
        if isinstance(mounted, list):
            yield from _iter_routes(mounted, prefix=path, around=(*around, routes))
