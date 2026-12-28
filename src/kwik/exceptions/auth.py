"""Exception classes for bearer-token authentication and auth sessions."""

from __future__ import annotations

from typing import TYPE_CHECKING

from fastapi import status

from .base import KwikError

if TYPE_CHECKING:
    from kwik.auth import AuthSession


class InvalidBearerTokenError(KwikError):
    """
    Exception raised when a bearer or refresh token is invalid, expired or revoked.

    The response carries the RFC 6750 challenge so clients know to refresh or sign in again.
    """

    def __init__(self, detail: str = "Invalid or expired token") -> None:
        """Initialize the invalid bearer token exception with a 401 status and the challenge header."""
        super().__init__(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=detail,
            headers={"WWW-Authenticate": 'Bearer error="invalid_token"'},
        )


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
    response.
    """

    def __init__(
        self,
        detail: str = "Invalid or expired token",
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

    def __init__(
        self,
        detail: str = "Refresh token reused; session revoked",
        *,
        record: AuthSession | None = None,
        ended_session_ids: tuple[str, ...] = (),
    ) -> None:
        """Initialize the exception with what is known of the sessions that have ended."""
        super().__init__(detail, record=record, ended_session_ids=ended_session_ids)


class MissingBearerTokenError(KwikError):
    """Exception raised when a request that needs a bearer token carries none."""

    def __init__(self, detail: str = "Not authenticated") -> None:
        """Initialize the missing bearer token exception with a 401 status and the challenge header."""
        super().__init__(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=detail,
            headers={"WWW-Authenticate": "Bearer"},
        )


class AuthSessionsNotConfiguredError(KwikError):
    """Exception raised when a session endpoint is called but the application configured no session store."""

    def __init__(self, detail: str = "Auth sessions are not configured") -> None:
        """Initialize the not-configured exception with a 501 status."""
        super().__init__(status_code=status.HTTP_501_NOT_IMPLEMENTED, detail=detail)


class NotSignedInError(KwikError):
    """
    Exception raised when a request has no cookie session that works, see `kwik.auth.CookieSessions`.

    The response has no ``WWW-Authenticate`` header, since there is no other header with which a client could sign in.
    """

    def __init__(self, detail: str = "Not signed in") -> None:
        """Initialize the not-signed-in exception with a 401 status."""
        super().__init__(status_code=status.HTTP_401_UNAUTHORIZED, detail=detail)


class OtherOriginError(KwikError):
    """
    Exception raised when a page of another origin has caused a request in which a cookie counts.

    A page of an origin in ``BACKEND_CORS_ORIGINS`` may do so.
    """

    def __init__(self, detail: str = "Request from another origin refused") -> None:
        """Initialize the other-origin exception with a 403 status."""
        super().__init__(status_code=status.HTTP_403_FORBIDDEN, detail=detail)
