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

    ``session`` is the record of the session, as it was before it was revoked. It is for the application, and not in
    the response. It is None when whoever raised the error did not give it.
    """

    def __init__(self, detail: str = "Invalid or expired token", *, session: AuthSession | None = None) -> None:
        """Initialize the exception as an invalid bearer token, with the record of the session that was revoked."""
        super().__init__(detail)
        self.session = session


class RefreshTokenReusedError(SessionRevokedError):
    """
    Exception raised when a refresh token is presented again that a later one has replaced.

    Somebody else may have it, so ``refresh_session`` has revoked the session. Everything that ``SessionRevokedError``
    says holds for it.
    """

    def __init__(
        self, detail: str = "Refresh token reused; session revoked", *, session: AuthSession | None = None
    ) -> None:
        """Initialize the exception with the record of the session that was revoked."""
        super().__init__(detail, session=session)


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
