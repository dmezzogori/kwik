"""
The refresh token in a cookie, where the setting ``REFRESH_TOKEN_COOKIE`` names one.

The login routes of kwik use these functions, and a login of your own can. The cookie goes to the routes under
``/login`` only, which read it, and no script can read it.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from kwik._security_core import _decode_expired_refresh_token

from ._cookies import _deletion, _refuse_other_sites, _write_cookie

if TYPE_CHECKING:
    from fastapi import Request, Response

    from kwik.schemas import Token
    from kwik.settings import BaseKwikSettings

__all__ = ["delete_refresh_cookie", "send_refresh_cookie"]


def _cookie_path(request: Request, settings: BaseKwikSettings) -> str:
    """Return the path of the login routes as the browser sees it, also in an application that is mounted."""
    return f"{request.scope.get('root_path', '')}{settings.API_V1_STR}/login"


def _refresh_cookie_deletion(request: Request, name: str, settings: BaseKwikSettings) -> str:
    """Return the ``Set-Cookie`` header that deletes the refresh cookie."""
    return _deletion(name, path=_cookie_path(request, settings), settings=settings)


def send_refresh_cookie(request: Request, response: Response, token: Token, *, settings: BaseKwikSettings) -> Token:
    """
    Put the refresh token of `token` into the cookie of `response`, and return the body for the client, without it.

    For a login of your own. `response` is the one that the client gets: the parameter of the route, or the response
    that the route returns itself. The cookie lasts as long as the refresh token. Without the setting
    ``REFRESH_TOKEN_COOKIE``, or without a refresh token, `token` comes back as it is and no cookie is set, so a route
    can always call it.

    Raises:
        OtherOriginError: With the setting, if a page of an origin that is not in ``BACKEND_CORS_ORIGINS`` has caused
            the request. The session is open by then, unless this error rolls it back.

    """
    name = settings.REFRESH_TOKEN_COOKIE
    if name is None:
        return token
    _refuse_other_sites(request, settings)
    if token.refresh_token is None:
        return token
    expiry = _decode_expired_refresh_token(token=token.refresh_token, settings=settings).exp or 0
    # A store may cut the life of a session, also to a moment that has passed.
    max_age = max(0, int(expiry - datetime.now(UTC).timestamp()))
    path = _cookie_path(request, settings)
    _write_cookie(response, name, token.refresh_token, path=path, max_age=max_age, settings=settings)
    return token.model_copy(update={"refresh_token": None})


def delete_refresh_cookie(request: Request, response: Response, *, settings: BaseKwikSettings) -> None:
    """
    Let `response` delete the refresh cookie, for a logout of your own. The session goes on until you revoke it.

    Without the setting ``REFRESH_TOKEN_COOKIE`` it does nothing.
    """
    if settings.REFRESH_TOKEN_COOKIE is not None:
        response.headers.append(
            "Set-Cookie", _refresh_cookie_deletion(request, settings.REFRESH_TOKEN_COOKIE, settings)
        )
