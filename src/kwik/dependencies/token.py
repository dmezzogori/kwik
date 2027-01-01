"""
Bearer-token authentication dependencies for FastAPI endpoints.

The token comes from an ``Authorization: Bearer`` header through ``HTTPBearer``, so the
OpenAPI document declares one HTTP bearer scheme. When the application configured an
:class:`~kwik.auth.AuthSessionStore`, every authenticated request also checks that the
token's session is still active.

``_bearer_payload`` decodes the token and checks its session once per request, however many
dependencies of the request need the token; FastAPI caches its result. It never raises an
authentication error: the dependencies that need a token decide whether its absence or its
error refuses the request.
"""

from typing import Annotated, Any, Final

from fastapi import Depends, WebSocket
from fastapi.requests import HTTPConnection  # noqa: TC002 - FastAPI resolves annotations at runtime
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from kwik._state import state_of
from kwik.auth import AuthSessionStore, require_active_session
from kwik.auth.store import _application_store
from kwik.exceptions.auth import InvalidBearerTokenError, MissingBearerTokenError
from kwik.exceptions.base import KwikError, TokenValidationError
from kwik.schemas import TokenPayload
from kwik.security import decode_token

from .session import Session  # noqa: TC001
from .settings import Settings  # noqa: TC001

bearer_scheme = HTTPBearer(auto_error=False, scheme_name="bearer")

_WEBSOCKET_ADVICE: Final = (
    "Declare it on a plain APIRouter, without these dependencies, and authenticate with "
    "kwik.security.authenticate_from_token, see "
    "https://davide.mezzogori.com/kwik/writing-endpoints/#websockets"
)


async def _http_request(connection: HTTPConnection) -> HTTPConnection:
    """
    Return the HTTP request that is to be authenticated.

    FastAPI calls a dependency with a parameter of the type ``Request`` without it for a WebSocket, and the error of
    that call does not say why.

    Raises:
        TypeError: For a WebSocket, with its path and what to do instead.

    """
    if isinstance(connection, WebSocket):
        msg = (
            f"WebSocket {connection.url.path} cannot be authenticated: the bearer, API key and cookie session "
            f"dependencies of kwik, and the routers that use them, need an HTTP request. {_WEBSOCKET_ADVICE}"
        )
        raise TypeError(msg)
    return connection


# `Any`, since FastAPI allows no `Depends` for a parameter of the type `Request`.
_HttpRequest = Annotated[Any, Depends(_http_request)]


async def _get_auth_session_store(
    request: HTTPConnection, session: Session, settings: Settings
) -> AuthSessionStore | None:
    """
    Return the application's auth session store, or None when it configured none.

    The store instance in ``app.state.auth_session_store`` wins. Otherwise the factory in
    ``app.state.auth_session_store_factory`` builds one from the request or WebSocket, its
    database session and the settings, so a store bound to that session needs no
    dependency override.
    """
    return _application_store(state_of(request), request=request, session=session, settings=settings)


AuthSessions = Annotated[AuthSessionStore | None, Depends(_get_auth_session_store)]


async def _bearer_token(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
) -> str | None:
    """Return the raw bearer token, or None when the header is missing or not a Bearer credential."""
    return None if credentials is None else credentials.credentials


async def _bearer_payload(
    request: _HttpRequest,
    raw_token: Annotated[str | None, Depends(_bearer_token)],
    settings: Settings,
    store: AuthSessions,
) -> TokenPayload | KwikError | None:
    """
    Decode the request's bearer token and check its auth session, once per request.

    Returns None when an API key already authenticated the request (``verify_api_key``, a
    router dependency, resolves first and sets ``request.state.api_key_user``) or when there
    is no bearer token. Otherwise returns the payload, or the error that refuses the token:
    an invalid or expired token, or a session that is not active. It never raises an
    authentication error; any other error, such as one of the store, propagates.
    """
    if getattr(request.state, "api_key_user", None) is not None or raw_token is None:
        return None
    try:
        payload = decode_token(token=raw_token, settings=settings)
    except TokenValidationError:
        return InvalidBearerTokenError()
    try:
        await require_active_session(payload=payload, store=store)
    except InvalidBearerTokenError as error:
        return error
    return payload


_BearerPayload = Annotated[TokenPayload | KwikError | None, Depends(_bearer_payload)]


async def get_token(payload: _BearerPayload) -> TokenPayload:
    """
    Get the decoded payload of the request's bearer token, after the auth-session check.

    The user is not loaded here. An ``AuthenticatedRouter`` checks the account on each of its
    routes; a route of another router that needs only the token accepts a deactivated user's
    token. When an API key authenticated the request, the key alone decides who made it: a bearer
    token sent with it is neither decoded nor checked, and the request is refused here as one
    without a token; such routes use ``resolved_user`` or ``ApiKeyContext``.

    This holds when ``verify_api_key`` runs before this dependency, as it does as a router or
    route dependency (``ApiKeyRouter``). FastAPI resolves an endpoint's parameters in declaration
    order, so a ``current_token`` parameter declared before an ``ApiKeyContext`` parameter still
    gets the bearer token.

    Raises:
        MissingBearerTokenError: If there is no bearer token, or an API key authenticated the request.
        InvalidBearerTokenError: If the token is invalid or expired, or its session is not active.

    """
    if payload is None:
        raise MissingBearerTokenError
    if isinstance(payload, KwikError):
        raise payload
    return payload


current_token = Annotated[TokenPayload, Depends(get_token)]


__all__ = ["AuthSessions", "bearer_scheme", "current_token", "get_token"]
