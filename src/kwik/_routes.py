"""The routes of an application with their dependencies, and what these say about who may call a route."""

from __future__ import annotations

import contextlib
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Literal

from fastapi.routing import iter_route_contexts
from starlette.routing import compile_path

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

    from fastapi import FastAPI
    from fastapi.dependencies.models import Dependant
    from fastapi.routing import RouteContext
    from starlette.routing import BaseRoute
    from starlette.types import Scope

_RULE_ATTRIBUTE: Final = "__kwik_access__"

# A method that may go into the log. The client chooses it, and there are servers that take any.
_METHOD: Final = re.compile(r"[A-Z]{1,20}")


@dataclass(frozen=True)
class AccessRule:
    """What the check of a gate asks of the caller."""

    requires: Literal["signed_in", "all", "any", "own"]
    permissions: tuple[str, ...] = ()


def with_rule[Check: Callable[..., Any]](check: Check, rule: AccessRule) -> Check:
    """Return `check` with the rule that `rules_of` finds on it, and on nothing that has copied its attributes."""
    # `functools.wraps` copies them, and what it makes may not call the check.
    setattr(check, _RULE_ATTRIBUTE, (check, rule))
    return check


def rules_of(dependant: Dependant) -> list[AccessRule]:
    """Return the rules of the gates among the dependencies of `dependant`, at any depth, in their order."""
    calls = [each.call for each in with_dependencies(dependant)]
    marks = [(call, getattr(call, _RULE_ATTRIBUTE, None)) for call in calls]
    # An object may have an answer for every attribute, so look at what it is.
    return [mark[1] for call, mark in marks if isinstance(mark, tuple) and mark[0] is call]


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
    yield from _iter_routes(app.routes)


def _iter_routes(
    routes: Sequence[BaseRoute], *, prefix: str = "", around: tuple[Sequence[BaseRoute], ...] = ()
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


def path_of_route(scope: Scope) -> str | None:
    """
    Return the template of the route that a request has been given to, as ``/api/v1/projects/{project_id}``, or None.

    It has the prefixes of the routers around the route, which ``scope["route"]`` does not know. For a request to an
    application that is mounted in another one it is the template within the inner one.
    """
    routes = getattr(scope.get("app"), "routes", None)
    if not isinstance(routes, list):
        return None
    endpoint = scope.get("endpoint")
    if endpoint is None:
        return None
    # By the endpoint, since ``scope["route"]`` is not always one of these: FastAPI makes copies for some.
    paths = [path for path, route in _iter_routes(routes) if route.endpoint is endpoint]
    if len(paths) > 1:
        # A function of several routes, or a router that is included more than once. The path of the request may begin
        # with a root path.
        paths = [each for each in paths if _ends_with(scope["path"], each)]
    # The longest one: a prefix that has a parameter may match a root path too.
    return max(paths, key=len, default=None)


def _ends_with(path: str, template: str) -> bool:
    """Return whether the end of a path has the form of a template."""
    try:
        pattern = compile_path(template)[0].pattern
    except ValueError:
        # A mount and a route in it may have a parameter of the same name, which one template cannot have.
        return False
    return re.search(pattern.removeprefix("^"), path) is not None


def describe_request(scope: Scope) -> str:
    """
    Return the method and the template of the route of a request, for a line about an error.

    Neither is a text that the client has chosen. What is not known is ``-``, and nothing is raised: whoever asks has
    another error in hand.
    """
    method = "WebSocket" if scope["type"] == "websocket" else str(scope.get("method", ""))
    if method != "WebSocket" and _METHOD.fullmatch(method) is None:
        method = "-"
    template = None
    with contextlib.suppress(Exception):
        template = path_of_route(scope)
    return f"{method} {template or '-'}"
