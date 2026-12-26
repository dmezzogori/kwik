"""API routers package for kwik framework."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

from fastapi import APIRouter, Depends
from fastapi.routing import APIRoute, APIWebSocketRoute, iter_route_contexts
from starlette.routing import Route, WebSocketRoute

from kwik._callables import describe_callable
from kwik.dependencies.api_key import verify_api_key
from kwik.dependencies.token import _WEBSOCKET_ADVICE, get_token
from kwik.dependencies.users import _get_current_user
from kwik.logging import logger

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from enum import Enum

    from fastapi import params


# What the two routers put on each of their routes. It needs an HTTP request.
_AUTHENTICATING = (get_token, _get_current_user, verify_api_key)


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

    """

    def __init__(
        self, prefix: str, *, dependencies: Sequence[params.Depends] = (), tags: list[str | Enum] | None = None
    ) -> None:
        """Initialize router with mandatory user authentication."""
        super().__init__(
            prefix=prefix,
            tags=[prefix.strip("/")] if tags is None else tags,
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

    """

    def __init__(
        self, prefix: str, *, dependencies: Sequence[params.Depends] = (), tags: list[str | Enum] | None = None
    ) -> None:
        """Initialize router with mandatory API key authentication."""
        super().__init__(
            prefix=prefix,
            tags=[prefix.strip("/")] if tags is None else tags,
            dependencies=[Depends(verify_api_key), *dependencies],
        )


__all__ = ["ApiKeyRouter", "AuthenticatedRouter"]
