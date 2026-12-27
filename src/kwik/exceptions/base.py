"""Base exception classes for Kwik framework."""

from __future__ import annotations

import math

from fastapi import HTTPException, status


class KwikError(Exception):
    """Base class for all Kwik exceptions."""

    def __init__(self, status_code: int, detail: str, headers: dict[str, str] | None = None) -> None:
        """Initialize Kwik exception with status code, detail message and optional response headers."""
        self.status_code = status_code
        self.detail = detail
        self.headers = headers
        super().__init__()

    def __str__(self) -> str:
        """Return the detail: a log, a traceback and a task have nothing else to say what happened."""
        return str(self.detail)

    @property
    def http_exc(self) -> HTTPException:
        """Convert Kwik exception to FastAPI HTTPException."""
        return HTTPException(status_code=self.status_code, detail=self.detail, headers=self.headers)


class BadRequestError(KwikError, ValueError):
    """
    Exception raised when a request asks for something that cannot be done; the client gets the text.

    It is a `ValueError` as well, so code that catches one catches this too.
    """

    def __init__(self, detail: str = "Bad request") -> None:
        """Initialize bad request exception with the message for the client."""
        super().__init__(status_code=status.HTTP_400_BAD_REQUEST, detail=detail)
        # The text of a `ValueError` is its argument.
        self.args = (detail,)


class DuplicatedEntityError(KwikError):
    """
    Exception raised when attempting to create a duplicate entity.

    ``constraint`` is the name of the unique constraint or unique index that refused the row, when the database has
    said so, for an application with more than one: it is neither in the response nor in the text of the error.
    """

    def __init__(self, detail: str = "Entity already exists", *, constraint: str | None = None) -> None:
        """Initialize duplicated entity exception with custom detail message, and the name of the constraint."""
        super().__init__(status_code=status.HTTP_409_CONFLICT, detail=detail)
        self.constraint = constraint


class AccessDeniedError(KwikError):
    """Exception raised when user lacks required privileges for an operation."""

    def __init__(self, detail: str = "Not enough privileges") -> None:
        """Initialize forbidden access exception with custom detail message."""
        super().__init__(status_code=status.HTTP_403_FORBIDDEN, detail=detail)


class NoAdministratorLeftError(KwikError):
    """
    Exception raised when a change would leave no active user who can administer access control.

    That is a user who holds ``role_update`` and ``permission_update``. The routes of kwik do not make such a change.
    """

    def __init__(self, detail: str = "The change would leave nobody who can administer access control") -> None:
        """Initialize the exception with custom detail message."""
        super().__init__(status_code=status.HTTP_409_CONFLICT, detail=detail)


class EntityNotFoundError(KwikError):
    """Exception raised when requested entity is not found."""

    def __init__(self, detail: str = "Entity not found") -> None:
        """Initialize not found exception with custom detail message."""
        super().__init__(status_code=status.HTTP_404_NOT_FOUND, detail=detail)


class TokenValidationError(KwikError):
    """Exception raised when authentication token is invalid or expired."""

    def __init__(self, detail: str = "Invalid token") -> None:
        """Initialize invalid token exception with custom detail message."""
        super().__init__(status_code=status.HTTP_400_BAD_REQUEST, detail=detail)


class FileTooLargeError(KwikError):
    """Exception raised when an uploaded file exceeds the size limit."""

    def __init__(self, detail: str = "File too large") -> None:
        """Initialize file-too-large exception with custom detail message."""
        super().__init__(status_code=status.HTTP_413_CONTENT_TOO_LARGE, detail=detail)


class TooManyRequestsError(KwikError):
    """
    Exception raised when a client has to wait before it may try again.

    The answer has the seconds in ``Retry-After``, as a whole number that is at least 1.
    """

    def __init__(self, retry_after: float, detail: str = "Too many requests") -> None:
        """Initialize the exception with the seconds to wait and the message for the client."""
        # Rounded up: a client that waits as long as it was told is not to be refused again.
        headers = {"Retry-After": str(max(1, math.ceil(retry_after)))}
        super().__init__(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=detail, headers=headers)
