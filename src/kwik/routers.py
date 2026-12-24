"""API routers package for kwik framework."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends
from fastapi.routing import APIWebSocketRoute, iter_route_contexts

from kwik._callables import describe_callable
from kwik.dependencies.api_key import verify_api_key
from kwik.dependencies.token import _WEBSOCKET_ADVICE, get_token
from kwik.dependencies.users import _get_current_user
from kwik.logging import logger

if TYPE_CHECKING:
    from collections.abc import Callable

    from fastapi import params


# What the two routers put on each of their routes. It needs an HTTP request.
_AUTHENTICATING = (get_token, _get_current_user, verify_api_key)


class _WarnsAboutWebSockets:
    """
    What a router does that authenticates HTTP requests: it warns about a WebSocket route, to which no client connects.

    A router whose class has replaced the dependencies of kwik by others does not warn, since these may take a
    WebSocket. It is a warning and no error, since the route works where ``app.dependency_overrides`` replaces the
    authentication.
    The connection fails with an error that says the same, see ``kwik.dependencies.token._http_request``.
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

    if not TYPE_CHECKING:  # a type checker takes the signatures of `APIRouter`

        def add_api_websocket_route(
            self, path: str, endpoint: Callable[..., Any], *args: object, **kwargs: object
        ) -> None:
            """Add a WebSocket route, as the decorator ``websocket`` does too, and warn about it."""
            super().add_api_websocket_route(path, endpoint, *args, **kwargs)
            self._warn_about_websocket(path, endpoint)

        def include_router(self, router: APIRouter, *, prefix: str = "", **kwargs: object) -> None:
            """Include a router, and warn about each WebSocket route that it has, at any depth."""
            super().include_router(router, prefix=prefix, **kwargs)
            for route in iter_route_contexts(router.routes):
                if isinstance(route.original_route, APIWebSocketRoute):
                    self._warn_about_websocket(f"{prefix}{route.path}", route.original_route.endpoint)


class AuthenticatedRouter(_WarnsAboutWebSockets, APIRouter):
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
    """

    def __init__(self, prefix: str) -> None:
        """Initialize router with mandatory user authentication."""
        super().__init__(
            prefix=prefix,
            tags=[prefix.strip("/")],
            # The second needs no result of the first. That one stays so that an override of it, such as one that
            # refuses more tokens, still runs on each route; it does not take the place of the second.
            dependencies=[Depends(get_token), Depends(_get_current_user)],
        )


class ApiKeyRouter(_WarnsAboutWebSockets, APIRouter):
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

    """

    def __init__(self, prefix: str) -> None:
        """Initialize router with mandatory API key authentication."""
        super().__init__(
            prefix=prefix,
            tags=[prefix.strip("/")],
            dependencies=[Depends(verify_api_key)],
        )


__all__ = ["ApiKeyRouter", "AuthenticatedRouter"]
