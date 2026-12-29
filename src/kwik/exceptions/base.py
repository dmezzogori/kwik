"""Base exception classes for Kwik framework."""

from __future__ import annotations

import math
from typing import Any, overload

from fastapi import HTTPException, status

type _Detail = str | dict[str, Any] | list[Any]
"""What an error says to the client: a text, or a value that JSON has."""


class KwikError(Exception):
    """
    Base class for all Kwik exceptions, and for those of an application.

    A class says what it is answered with, and each raise can say something else::

        class OrderClosedError(KwikError):
            status_code = 409
            detail = "The order is closed"
            code = "order_closed"

        raise OrderClosedError("Closed since May")

    One positional argument is the detail, and two are the status and the detail. The class says what is not given.

    ``code`` is for a client that has to tell one error from another without reading its text. It is in the answer
    beside the detail when the setting ``ERROR_CODES`` is on.
    """

    status_code: int
    detail: Any
    # A text. An application may have given its errors a code of another type before kwik had one, and may keep it.
    code: Any = None
    headers: dict[str, str] | None = None

    @overload
    def __init__(
        self,
        status_code: int,
        detail: _Detail,
        headers: dict[str, str] | None = None,
        *,
        code: str | None = None,
    ) -> None: ...

    @overload
    def __init__(
        self,
        detail: _Detail | None = None,
        *,
        status_code: int | None = None,
        headers: dict[str, str] | None = None,
        code: str | None = None,
    ) -> None: ...

    def __init__(self, *arguments: Any, **given: Any) -> None:
        """
        Set what is given, and the rest as the class has it.

        Raises:
            TypeError: If neither the class nor the raise has a status.

        """
        super().__init__()
        if len(arguments) == 1 and "detail" not in given:
            given["detail"] = arguments[0]
            arguments = ()
        self._say(*arguments, **given)

    def _say(
        self,
        status_code: int | None = None,
        detail: _Detail | None = None,
        headers: dict[str, str] | None = None,
        *,
        code: str | None = None,
    ) -> None:
        """Set the four attributes on the error itself, each from its class where it is None."""
        status_code = getattr(self, "status_code", None) if status_code is None else status_code
        if status_code is None:
            msg = f"{type(self).__name__} has no status_code: give the class one, or the raise"
            raise TypeError(msg)
        self.status_code = status_code
        # None too, if nobody has anything to say.
        self.detail = getattr(self, "detail", None) if detail is None else detail
        self.code = self.code if code is None else code
        headers = self.headers if headers is None else headers
        # A copy: whoever catches the error may add one, and the class is for all of them.
        self.headers = None if headers is None else dict(headers)

    def __str__(self) -> str:
        """Return the detail: a log, a traceback and a task have nothing else to say what happened."""
        return str(self.detail)

    @property
    def http_exc(self) -> HTTPException:
        """Convert Kwik exception to FastAPI HTTPException, which has no code."""
        return HTTPException(status_code=self.status_code, detail=self.detail, headers=self.headers)


class BadRequestError(KwikError, ValueError):
    """
    Exception raised when a request asks for something that cannot be done; the client gets the text.

    It is a `ValueError` as well, so code that catches one catches this too.
    """

    status_code = status.HTTP_400_BAD_REQUEST
    detail = "Bad request"
    code = "bad_request"

    def __init__(
        self,
        detail: _Detail | None = None,
        *,
        status_code: int | None = None,
        headers: dict[str, str] | None = None,
        code: str | None = None,
    ) -> None:
        """Initialize bad request exception with the message for the client."""
        super().__init__(detail, status_code=status_code, headers=headers, code=code)
        # The text of a `ValueError` is its argument.
        self.args = (self.detail,)


class DuplicatedEntityError(KwikError):
    """
    Exception raised when attempting to create a duplicate entity.

    ``constraint`` is the name of the unique constraint or unique index that refused the row, when the database has
    said so, for an application with more than one: it is neither in the response nor in the text of the error.
    """

    status_code = status.HTTP_409_CONFLICT
    detail = "Entity already exists"
    code = "duplicated_entity"

    def __init__(self, detail: _Detail | None = None, *, constraint: str | None = None) -> None:
        """Initialize duplicated entity exception with custom detail message, and the name of the constraint."""
        super().__init__(detail)
        self.constraint = constraint


class AccessDeniedError(KwikError):
    """Exception raised when user lacks required privileges for an operation."""

    status_code = status.HTTP_403_FORBIDDEN
    detail = "Not enough privileges"
    code = "access_denied"


class NoAdministratorLeftError(KwikError):
    """
    Exception raised when a change would leave no active user who can administer access control.

    That is a user who holds ``role_update`` and ``permission_update``. The routes of kwik do not make such a change.
    """

    status_code = status.HTTP_409_CONFLICT
    detail = "The change would leave nobody who can administer access control"
    code = "no_administrator_left"


class EntityNotFoundError(KwikError):
    """Exception raised when requested entity is not found."""

    status_code = status.HTTP_404_NOT_FOUND
    detail = "Entity not found"
    code = "entity_not_found"


class StoredFileNotFoundError(EntityNotFoundError):
    """Exception raised when there is no stored file of a name, see `kwik.utils.find_file`."""

    detail = "File not found"
    code = "stored_file_not_found"


class TokenValidationError(KwikError):
    """Exception raised when authentication token is invalid or expired."""

    status_code = status.HTTP_400_BAD_REQUEST
    detail = "Invalid token"
    code = "token_validation"


class FileTooLargeError(KwikError):
    """Exception raised when an uploaded file exceeds the size limit."""

    status_code = status.HTTP_413_CONTENT_TOO_LARGE
    detail = "File too large"
    code = "file_too_large"


class TooManyRequestsError(KwikError):
    """
    Exception raised when a client has to wait before it may try again.

    The answer has the seconds in ``Retry-After``, as a whole number that is at least 1.
    """

    status_code = status.HTTP_429_TOO_MANY_REQUESTS
    detail = "Too many requests"
    code = "too_many_requests"

    def __init__(self, retry_after: float, detail: _Detail | None = None) -> None:
        """Initialize the exception with the seconds to wait and the message for the client."""
        # Rounded up: a client that waits as long as it was told is not to be refused again.
        super().__init__(detail, headers={"Retry-After": str(max(1, math.ceil(retry_after)))})
