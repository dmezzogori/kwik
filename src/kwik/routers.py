"""API routers package for kwik framework."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Literal

from fastapi import APIRouter, Depends
from fastapi.routing import APIRoute, APIWebSocketRoute, iter_route_contexts
from starlette.routing import Route, WebSocketRoute

from kwik._callables import describe_callable
from kwik._routes import AccessRule, iter_all_routes, rules_of, with_dependencies
from kwik.dependencies.api_key import verify_api_key
from kwik.dependencies.token import _WEBSOCKET_ADVICE, get_token
from kwik.dependencies.users import _get_current_user, _resolve_current_user
from kwik.logging import logger

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from enum import Enum

    from fastapi import FastAPI, params
    from fastapi.dependencies.models import Dependant
    from fastapi.routing import RouteContext


# What the two routers put on each of their routes. It needs an HTTP request.
_AUTHENTICATING = (get_token, _get_current_user, verify_api_key)
# What asks who is calling, wherever it is declared.
_ASKING_WHO = (*_AUTHENTICATING, _resolve_current_user)


type _Requires = Literal["public", "undeclared", "signed_in", "all", "any", "own"]

_HTTP_ADVICE: Final = (
    "Declare it with the decorators of the router, such as get and post, see "
    "https://davide.mezzogori.com/kwik/writing-endpoints/#router"
)


class _WarnsAboutRoutes:
    """
    What a router does that authenticates HTTP requests: it warns about the routes that it cannot authenticate.

    To a WebSocket route no client connects. A router whose class has replaced the dependencies of kwik by others does
    not warn, since these may take a WebSocket. It is a warning and no error, since the route works where
    ``app.dependency_overrides`` replaces the authentication.
    The connection fails with an error that says the same, see ``kwik.dependencies.token._http_request``.

    A plain route of Starlette, which ``route``, ``websocket_route`` and the methods behind them declare, is open to
    anybody: no dependency runs for it, whichever the router has, so a class with others warns too. That is no error
    either, since the route works. A mounted application, which FastAPI documents as independent, does not warn.
    """

    prefix: str
    dependencies: list[params.Depends]

    def _warn_about_websocket(self, path: str, endpoint: Callable[..., Any]) -> None:
        if not any(each.dependency in _AUTHENTICATING for each in self.dependencies):
            return
        logger.warning(
            "The WebSocket route {} ({}) is on a router of the class {}, whose dependencies need an HTTP request to "
            "authenticate: every connection fails, unless dependency overrides replace them. {}",
            f"{self.prefix}{path}",
            describe_callable(endpoint),
            type(self).__name__,
            _WEBSOCKET_ADVICE,
        )

    def _warn_about_plain_route(self, path: str, endpoint: Callable[..., Any], advice: str) -> None:
        if not self.dependencies:
            return
        logger.warning(
            "The route {} ({}) on a router of the class {} has no authentication: anybody can call it, unless its "
            "function checks the request itself. It is a plain route of Starlette: no dependency of the router runs "
            "for it, and it does not get the prefix of the router on which it is declared. {}",
            path,
            describe_callable(endpoint),
            type(self).__name__,
            advice,
        )

    if not TYPE_CHECKING:  # a type checker takes the signatures of `APIRouter`

        def add_api_websocket_route(
            self, path: str, endpoint: Callable[..., Any], *args: object, **kwargs: object
        ) -> None:
            """Add a WebSocket route, as the decorator ``websocket`` does too, and warn about it."""
            super().add_api_websocket_route(path, endpoint, *args, **kwargs)
            self._warn_about_websocket(path, endpoint)

        def add_route(self, path: str, endpoint: Callable[..., Any], *args: object, **kwargs: object) -> None:
            """Add a plain route of Starlette, as the decorator ``route`` does too, and warn about it."""
            super().add_route(path, endpoint, *args, **kwargs)
            self._warn_about_plain_route(path, endpoint, _HTTP_ADVICE)

        def add_websocket_route(self, path: str, endpoint: Callable[..., Any], *args: object, **kwargs: object) -> None:
            """Add a plain WebSocket route, as the decorator ``websocket_route`` does too, and warn about it."""
            super().add_websocket_route(path, endpoint, *args, **kwargs)
            self._warn_about_plain_route(path, endpoint, _WEBSOCKET_ADVICE)

        def include_router(self, router: APIRouter, *, prefix: str = "", **kwargs: object) -> None:
            """Include a router, and warn about the WebSocket routes and the plain routes in it, at any depth."""
            super().include_router(router, prefix=prefix, **kwargs)
            for route in iter_route_contexts(router.routes):
                original, path = route.original_route, f"{prefix}{route.path}"
                if isinstance(original, APIWebSocketRoute):
                    self._warn_about_websocket(path, original.endpoint)
                elif isinstance(original, WebSocketRoute):
                    self._warn_about_plain_route(f"{self.prefix}{path}", original.endpoint, _WEBSOCKET_ADVICE)
                elif isinstance(original, Route) and not isinstance(original, APIRoute):
                    self._warn_about_plain_route(f"{self.prefix}{path}", original.endpoint, _HTTP_ADVICE)


class AuthenticatedRouter(_WarnsAboutRoutes, APIRouter):
    """
    Router that requires bearer-token authentication for all registered routes.

    This router extends FastAPI's APIRouter to automatically authenticate the user of the bearer
    token on all routes registered with it, ensuring that only authenticated users can access
    the endpoints.

    Features:
    - Automatic bearer token validation for all routes via the get_token dependency
    - Auth-session check on every request when the application configured a store
    - Refusal of the token of an account that is inactive or gone, or whose password changed
      since, also on a route that does not ask for the user
    - Consistent authentication enforcement across route groups

    The router automatically adds two dependencies to all routes: get_token, which reads the
    ``Authorization: Bearer`` header, validates the token and provides the decoded token payload
    to handlers, and the one behind ``current_user``, which loads the user. A route that asks for
    the user, a ``UserContext`` or a permission shares that load, so it costs a statement only
    where the route asks for none of them.

    It is for HTTP routes: a WebSocket route belongs on a plain ``APIRouter`` and authenticates
    with ``kwik.security.authenticate_from_token``. One that is declared here logs a warning, and
    its connections fail with a ``TypeError``.

    ``route``, ``websocket_route`` and the methods behind them, which come from Starlette, declare
    routes for which no dependency runs: anybody can call them. Each logs a warning.

    Args:
        prefix: URL prefix for all routes on this router.
        dependencies: What else runs for every route, after the authentication and in this order, such as
            ``has_permission("posts:read")``. Give it here: FastAPI copies the dependencies of a router when a route is
            declared, so one that is added to ``router.dependencies`` later does not run for the routes above it.
        tags: The OpenAPI tags of the routes. Without them the prefix is the tag.
        max_body_size: The largest body of a request, in bytes, in the place of ``REQUEST_MAX_BYTES`` of the settings.
        responses: What the OpenAPI document says of other answers of the routes, as from
            ``kwik.exceptions.error_responses``.

    """

    def __init__(
        self,
        prefix: str,
        *,
        dependencies: Sequence[params.Depends] = (),
        tags: list[str | Enum] | None = None,
        max_body_size: int | None = None,
        responses: dict[int | str, dict[str, Any]] | None = None,
    ) -> None:
        """Initialize router with mandatory user authentication."""
        super().__init__(
            prefix=prefix,
            tags=[prefix.strip("/")] if tags is None else tags,
            max_body_size=max_body_size,
            responses=responses,
            # The second needs no result of the first. That one stays so that an override of it, such as one that
            # refuses more tokens, still runs on each route; it does not take the place of the second.
            dependencies=[Depends(get_token), Depends(_get_current_user), *dependencies],
        )


class ApiKeyRouter(_WarnsAboutRoutes, APIRouter):
    """
    Router that authenticates requests via API key.

    Injects ``verify_api_key`` as a router-level dependency, requiring
    every endpoint on this router to present a valid ``X-API-Key`` header.
    Structurally identical to ``AuthenticatedRouter`` but uses API key
    validation instead of JWT bearer token validation.

    The resolved user is stored on ``request.state.api_key_user``, which
    allows shared dependencies like ``has_permission`` to work
    transparently on both router types.

    It is for HTTP routes too, see ``AuthenticatedRouter``.

    Args:
        prefix: URL prefix for all routes on this router.
        dependencies: What else runs for every route, after the authentication, as for ``AuthenticatedRouter``.
        tags: The OpenAPI tags of the routes. Without them the prefix is the tag.
        max_body_size: The largest body of a request, in bytes, in the place of ``REQUEST_MAX_BYTES`` of the settings.
        responses: What the OpenAPI document says of other answers of the routes, as from
            ``kwik.exceptions.error_responses``.

    """

    def __init__(
        self,
        prefix: str,
        *,
        dependencies: Sequence[params.Depends] = (),
        tags: list[str | Enum] | None = None,
        max_body_size: int | None = None,
        responses: dict[int | str, dict[str, Any]] | None = None,
    ) -> None:
        """Initialize router with mandatory API key authentication."""
        super().__init__(
            prefix=prefix,
            tags=[prefix.strip("/")] if tags is None else tags,
            max_body_size=max_body_size,
            responses=responses,
            dependencies=[Depends(verify_api_key), *dependencies],
        )


@dataclass(frozen=True)
class RouteAccess:
    """
    What a route asks of its caller, as `route_access` lists it.

    ``requires`` is one of

    - ``"public"``: no dependency of kwik asks who is calling. One of your own may, which kwik cannot know.
    - ``"undeclared"``: it asks who is calling, and does not say who may call it, so every signed-in user may.
    - ``"signed_in"``: every signed-in user may call it, and it says so, as with ``signed_in_only``.
    - ``"all"``: the caller needs each of the ``permissions``, see ``has_permission``.
    - ``"any"``: the caller needs one of the ``permissions``, see ``has_any_permission``.
    - ``"own"``: a check of your own decides, see ``declares_access``.
    """

    method: str
    """The HTTP method, or ``WEBSOCKET``. ``*`` stands for every method, on a plain route that names none."""
    path: str
    requires: _Requires
    permissions: tuple[str, ...]
    """The names as the route has written them, for ``"all"`` and ``"any"``."""


def route_access(app: FastAPI) -> list[RouteAccess]:
    """
    List the routes of an application with what each asks of its caller, in the order in which they are declared.

    A route has a row for each of its methods. Several ``has_permission`` of a route count as one, and where it has
    gates of other kinds too, each has a row of its own: the caller has to pass all of them.

    The routes of routers and applications that are mounted are in the list, with their whole path. What is mounted
    without routes, as static files, is not, and neither are a frontend of FastAPI and an application that is mounted
    inside an ASGI middleware.

    ``app`` is the FastAPI application: with ``Kwik`` that is ``Kwik(...).app``.
    """
    return [
        RouteAccess(method=method, path=path, requires=requires, permissions=permissions)
        for path, route in iter_all_routes(app)
        # What is mounted has no function of its own.
        if route.endpoint is not None
        for method in _methods_of(route)
        for requires, permissions in _requirements_of(getattr(route, "dependant", None))
    ]


def _methods_of(route: RouteContext) -> list[str]:
    if isinstance(route.original_route, WebSocketRoute | APIWebSocketRoute):
        return ["WEBSOCKET"]
    if route.methods is None:
        return ["*"]
    # Starlette adds HEAD to each GET.
    return sorted(route.methods - {"HEAD"} if "GET" in route.methods else route.methods)


def _requirements_of(
    dependant: Dependant | None,
) -> list[tuple[_Requires, tuple[str, ...]]]:
    """Return what a route with these dependencies asks of its caller. A plain route of Starlette has none."""
    if dependant is None:
        return [("public", ())]
    # A dict, not a set, for the order.
    rules = dict.fromkeys(rules_of(dependant))
    names = dict.fromkeys(name for rule in rules if rule.requires == "all" for name in rule.permissions)
    needed = [AccessRule("all", tuple(names))] if names else []
    needed += [rule for kind in ("any", "own") for rule in rules if rule.requires == kind]
    if needed or rules:
        return [(rule.requires, rule.permissions) for rule in needed or rules]
    asks = any(each.call is known for each in with_dependencies(dependant) for known in _ASKING_WHO)
    return [("undeclared" if asks else "public", ())]


__all__ = ["ApiKeyRouter", "AuthenticatedRouter", "RouteAccess", "route_access"]
