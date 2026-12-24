"""API routers package for kwik framework."""

from __future__ import annotations

from fastapi import APIRouter, Depends

from kwik.dependencies.api_key import verify_api_key
from kwik.dependencies.token import get_token
from kwik.dependencies.users import _get_current_user


class AuthenticatedRouter(APIRouter):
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
    with ``kwik.security.authenticate_from_token``.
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


class ApiKeyRouter(APIRouter):
    """
    Router that authenticates requests via API key.

    Injects ``verify_api_key`` as a router-level dependency, requiring
    every endpoint on this router to present a valid ``X-API-Key`` header.
    Structurally identical to ``AuthenticatedRouter`` but uses API key
    validation instead of JWT bearer token validation.

    The resolved user is stored on ``request.state.api_key_user``, which
    allows shared dependencies like ``has_permission`` to work
    transparently on both router types.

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
