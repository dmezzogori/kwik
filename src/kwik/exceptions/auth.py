"""Exception classes for bearer-token authentication and auth sessions."""

from typing import TYPE_CHECKING

from fastapi import status

from .base import KwikError

if TYPE_CHECKING:
    from kwik.auth import AuthSession

    from .base import _Detail


class InvalidBearerTokenError(KwikError):
    """
    Exception raised when a bearer or refresh token is invalid, expired or revoked.

    The response carries the RFC 6750 challenge so clients know to refresh or sign in again.
    """

    status_code = status.HTTP_401_UNAUTHORIZED
    detail = "Invalid or expired token"
    code = "invalid_bearer_token"
    headers = {"WWW-Authenticate": 'Bearer error="invalid_token"'}  # noqa: RUF012 - each error gets a copy


class SessionRevokedError(InvalidBearerTokenError):
    """
    Exception raised when a refresh revoked the session it was refused for.

    ``refresh_session`` raises it after ``store.revoke(...)``, on refresh-token reuse and for an
    impersonation session whose parent session is missing or inactive. The response is the same
    401 with the same challenge as :class:`InvalidBearerTokenError`. Under a ``Kwik`` app, kwik
    commits the request's database session before this error propagates (and only for this
    error), so a revocation a store wrote through that session is durable. This holds only if
    this error itself propagates out of the endpoint (or the endpoint returns normally). Do not catch it and
    raise a different exception, such as an ``HTTPException`` carrying ``Set-Cookie``: the request session is
    then rolled back and the revocation is lost. To add headers, set
    ``exc.headers = {**(exc.headers or {}), ...}`` on the caught instance and re-raise it with a bare
    ``raise``, or register an exception handler, or make the store's ``revoke`` commit on its own.

    ``record`` is the record of the session, as it was before it was revoked. It is None when whoever raised the error
    did not give it. ``ended_session_ids`` are the ids of the sessions that have ended, those of the impersonations
    opened from it included, and empty when the store does not say. Both are for the application, and not in the
    response. The code is that of :class:`InvalidBearerTokenError`, as the detail is.
    """

    def __init__(
        self,
        detail: _Detail | None = None,
        *,
        record: AuthSession | None = None,
        ended_session_ids: tuple[str, ...] = (),
    ) -> None:
        """Initialize the exception as an invalid bearer token, with what is known of the sessions that have ended."""
        super().__init__(detail)
        self.record = record
        self.ended_session_ids = ended_session_ids


class RefreshTokenReusedError(SessionRevokedError):
    """
    Exception raised when a refresh token is presented again that a later one has replaced.

    Somebody else may have it, so ``refresh_session`` has revoked the session. Everything that ``SessionRevokedError``
    says holds for it.
    """

    detail = "Refresh token reused; session revoked"
    code = "refresh_token_reused"


class MissingBearerTokenError(KwikError):
    """Exception raised when a request that needs a bearer token carries none."""

    status_code = status.HTTP_401_UNAUTHORIZED
    detail = "Not authenticated"
    code = "missing_bearer_token"
    headers = {"WWW-Authenticate": "Bearer"}  # noqa: RUF012 - each error gets a copy


class AuthSessionsNotConfiguredError(KwikError):
    """Exception raised when a session endpoint is called but the application configured no session store."""

    status_code = status.HTTP_501_NOT_IMPLEMENTED
    detail = "Auth sessions are not configured"
    code = "auth_sessions_not_configured"


class NotSignedInError(KwikError):
    """
    Exception raised when a request has no cookie session that works, see `kwik.auth.CookieSessions`.

    The response has no ``WWW-Authenticate`` header, since there is no other header with which a client could sign in.
    """

    status_code = status.HTTP_401_UNAUTHORIZED
    detail = "Not signed in"
    code = "not_signed_in"


class OtherOriginError(KwikError):
    """
    Exception raised when a page of another origin has caused a request in which a cookie counts.

    A page of an origin in ``BACKEND_CORS_ORIGINS`` may do so.
    """

    status_code = status.HTTP_403_FORBIDDEN
    detail = "Request from another origin refused"
    code = "other_origin"


class LastLoginError(KwikError):
    """
    Exception raised when an account would lose its last way to sign in, see `kwik.auth.LinkedLogins.unlink`.

    That is the link to an external login of an account that has no password and no other link.
    """

    status_code = status.HTTP_409_CONFLICT
    detail = "The account would have no way left to sign in"
    code = "last_login"
