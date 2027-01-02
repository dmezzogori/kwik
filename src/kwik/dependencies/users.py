"""
User authentication dependencies for FastAPI endpoints.

``_bearer_user`` loads the bearer token's user, and the impersonator under impersonation, once
per request, however many dependencies of the request need the user; FastAPI caches its
result. It never raises an authentication error: ``current_user`` and ``resolved_user`` decide
whether the request is refused.
"""

from typing import Annotated

from fastapi import Depends, Request

from kwik.crud import Context, crud_users
from kwik.database import set_audit_user
from kwik.exceptions import AccessDeniedError
from kwik.exceptions.auth import InvalidBearerTokenError, MissingBearerTokenError
from kwik.exceptions.base import KwikError
from kwik.models import UserColumns
from kwik.security import _assert_acting_account_active

from .session import Session  # noqa: TC001
from .settings import Settings  # noqa: TC001
from .token import _BearerPayload  # noqa: TC001


async def _bearer_user(payload: _BearerPayload, session: Session, settings: Settings) -> UserColumns | KwikError | None:
    """
    Load the user of the request's bearer token, once per request.

    Returns None when there is no bearer payload (no token, or an API key authenticated the
    request), the token's own error when it was refused, ``AccessDeniedError`` when the token
    names no user or a user that does not exist, the ``InvalidBearerTokenError`` of an acting
    account that is missing or inactive, whose password changed or which may not impersonate the
    user any more, and otherwise the user.
    It never raises an authentication error; any other error propagates.
    """
    if payload is None or isinstance(payload, KwikError):
        return payload
    if payload.sub is None:
        return AccessDeniedError()
    # With the `select_options`: this is the user of the request, whose rights are asked and whom endpoints get.
    user = await crud_users.get(entity_id=payload.sub, context=Context(session=session, user=None))
    if user is None:
        return AccessDeniedError()
    try:
        await _assert_acting_account_active(user=user, payload=payload, session=session, settings=settings)
    except InvalidBearerTokenError as error:
        return error
    if settings.RECORD_AUDIT_USER:
        set_audit_user(session, user.id)
    return user


_BearerUser = Annotated[UserColumns | KwikError | None, Depends(_bearer_user)]


def _require(user: UserColumns | KwikError | None) -> UserColumns:
    """
    Return ``user``, or raise the error that refuses the request.

    Raises:
        MissingBearerTokenError: If there is no bearer payload.
        KwikError: The error ``_bearer_user`` returned.

    """
    if user is None:
        raise MissingBearerTokenError
    if isinstance(user, KwikError):
        raise user
    return user


async def _get_current_user(user: _BearerUser) -> UserColumns:
    """
    Get the user of the request's bearer token.

    When an API key authenticated the request, the key alone decides who made it: a bearer
    token sent with it is neither decoded nor checked, and the request is refused here as one
    without a token; such routes use ``resolved_user`` or ``ApiKeyContext``.

    This holds when ``verify_api_key`` runs before this dependency, as it does as a router or
    route dependency (``ApiKeyRouter``). FastAPI resolves an endpoint's parameters in declaration
    order, so a ``current_user`` parameter declared before an ``ApiKeyContext`` parameter still
    gets the bearer token's user.

    Raises:
        MissingBearerTokenError: 401 if there is no bearer token, or an API key authenticated the request.
        InvalidBearerTokenError: 401 if the token is invalid or expired, its session is not
            active, or the acting account (the impersonator under impersonation) is missing or inactive.
        AccessDeniedError: 403 if the user is not found.

    """
    return _require(user)


async def _resolve_current_user(request: Request, user: _BearerUser) -> UserColumns:
    """
    Resolve the current user from either an API key or a bearer token.

    Checks ``request.state.api_key_user`` first (set by ``verify_api_key`` on ``ApiKeyRouter``),
    then the bearer token, whose auth session is checked when the application configured a
    store. This allows ``has_permission`` to work transparently on both ``AuthenticatedRouter``
    and ``ApiKeyRouter``.

    An API key wins over a bearer header sent with it, and the token is neither decoded nor
    checked, when ``verify_api_key`` runs before this dependency, as it does as a router or route
    dependency (``ApiKeyRouter``). In an endpoint that declares a ``resolved_user`` parameter
    before an ``ApiKeyContext`` parameter, the bearer token still decides.

    Raises:
        MissingBearerTokenError: 401 if neither an API key user nor a bearer token is present.
        InvalidBearerTokenError: 401 if the token is invalid or expired, its session is not
            active, or the acting account (the impersonator under impersonation) is missing or inactive.
        AccessDeniedError: 403 if the user is not found in the database.

    """
    api_key_user = getattr(request.state, "api_key_user", None)
    if api_key_user is not None:
        return api_key_user
    return _require(user)


# For the type of an application: `Annotated[User, Depends(get_current_user)]`. It is the same function, so an override
# in `app.dependency_overrides` counts for both.
get_current_user = _get_current_user

current_user = Annotated[UserColumns, Depends(_get_current_user)]
resolved_user = Annotated[UserColumns, Depends(_resolve_current_user)]

__all__ = ["current_user", "get_current_user", "resolved_user"]
