"""Exception handlers for FastAPI error responses."""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING, Final

from sqlalchemy.exc import SQLAlchemyError
from starlette.responses import JSONResponse

from kwik._callables import is_coroutine_callable
from kwik.concurrency import run_blocking
from kwik.database import _is_not_connected
from kwik.logging import logger

from .base import KwikError

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from fastapi import Request
    from sqlalchemy.exc import IntegrityError, OperationalError
    from sqlalchemy.exc import TimeoutError as PoolTimeoutError
    from sqlalchemy.orm.exc import StaleDataError
    from starlette.responses import Response

    type AsyncHandler = Callable[[Request, SQLAlchemyError], Awaitable[Response]]

RETRY_AFTER_SECONDS: Final[int] = 5
"""After how long a client that got no database connection is asked to come back."""

# The SQLSTATE codes of a violated foreign key. Since PostgreSQL 18 one with RESTRICT has a code of its own.
_FOREIGN_KEY_CODES: Final = frozenset({"23503", "23001"})


def _describe_request(request: Request) -> str:
    """Return the method and the path of a request, or of a WebSocket, which has no method."""
    return f"{request.scope.get('method', 'WebSocket')} {request.url.path}"


async def kwik_exception_handler(request: Request, exc: KwikError) -> JSONResponse:  # noqa: ARG001
    """Handle KwikException by returning JSON response with error details."""
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail},
        headers=exc.headers,
    )


async def value_error_handler(request: Request, exc: ValueError) -> JSONResponse:
    """
    Map a `ValueError` to a Bad Request JSON response, and log a warning.

    Raise `BadRequestError` for a mistake of the client. Any other `ValueError` is most often one of the server: `int()`
    and many libraries raise it. kwik 3 will answer it with a 500, as every error that nobody caught.

    Until then the message of a plain `ValueError` is sent to the client. Subclasses (a pydantic `ValidationError`, a
    `UnicodeDecodeError`, a `json.JSONDecodeError`) describe internals and may quote the data that failed, so they get
    a generic message. The warning names the class of the error, the method and the path, and not the message.
    """
    if isinstance(exc, KwikError):
        # A `BadRequestError`, in an application that has registered only this handler.
        return await kwik_exception_handler(request, exc)
    logger.warning(
        "{} in {}: answered with 400. kwik 3 will answer with 500: raise kwik.exceptions.BadRequestError if the "
        "request is wrong, and correct the code if it is not",
        type(exc).__name__,
        _describe_request(request),
    )
    return JSONResponse(status_code=400, content={"detail": str(exc) if type(exc) is ValueError else "Invalid request"})


def _handler_of_the_application(
    request: Request, exc: SQLAlchemyError, own: Callable[..., Awaitable[Response]]
) -> AsyncHandler | None:
    """
    Return the handler that the application has registered for the class of `exc` or for a wider one, if there is any.

    Starlette calls the handler of the closest class, and that is `own`, one of kwik. An application with a handler for
    `SQLAlchemyError` or `DBAPIError` answers these errors itself, so kwik leaves them to it. One for `Exception` is for
    what nobody else answers, and is not looked for.
    """
    handlers = request.app.exception_handlers
    for error_class in type(exc).__mro__:
        handler = handlers.get(error_class) if issubclass(error_class, SQLAlchemyError) else None
        if handler is not None and handler is not own:
            return handler if is_coroutine_callable(handler) else partial(run_blocking, handler)
    return None


def _answer_no_connection(request: Request, reason: str) -> JSONResponse:
    """Answer 503 with ``Retry-After`` to a request that got no database connection, and log one line."""
    logger.error("No database connection for {}: {}. Answered with 503", _describe_request(request), reason)
    return JSONResponse(
        status_code=503,
        content={"detail": "The server is busy, try again later"},
        headers={"Retry-After": str(RETRY_AFTER_SECONDS)},
    )


async def pool_timeout_handler(request: Request, exc: PoolTimeoutError) -> JSONResponse:
    """
    Answer 503 with ``Retry-After`` when a request waited in vain for a connection of the pool, and log one line.

    The server is not broken, so a client or a proxy may try again. The line gives the size of the pool and its timeout.
    """
    return _answer_no_connection(request, exc.args[0])


async def operational_error_handler(request: Request, exc: OperationalError) -> Response:
    """
    Answer 503 with ``Retry-After`` when PostgreSQL refused the connection or could not be reached, and log one line.

    The line has what PostgreSQL or libpq said, which names the server, the user or the database, and no password. That
    text is all there is, in the language of the server: libpq gives no code for it. So a wrong password or a database
    that does not exist cannot be told from a server that is full, and gets the same answer.

    Any other `OperationalError` is raised again, as one that nobody caught: a connection that is lost during a
    statement or a commit leaves open whether the write took effect. A handler that the application has registered for a
    wider class, such as `SQLAlchemyError`, answers in the place of this one.
    """
    if handler := _handler_of_the_application(request, exc, operational_error_handler):
        return await handler(request, exc)
    if not _is_not_connected(exc):
        raise exc
    return _answer_no_connection(request, " ".join(str(exc.orig).split()))


async def integrity_error_handler(request: Request, exc: IntegrityError) -> Response:
    """
    Answer 409 when a statement or a commit violated a foreign key and nobody caught the error, and log a warning.

    The client wanted to delete a row that others refer to, or to refer to one that does not exist. It gets a text
    without names and values; the warning has the name of the constraint.

    Any other `IntegrityError` is raised again, as one that nobody caught. A handler that the application has registered
    for a wider class, such as `SQLAlchemyError`, answers in the place of this one.
    """
    if handler := _handler_of_the_application(request, exc, integrity_error_handler):
        return await handler(request, exc)
    if getattr(exc.orig, "sqlstate", None) not in _FOREIGN_KEY_CODES:
        raise exc
    constraint = getattr(getattr(exc.orig, "diag", None), "constraint_name", None)
    logger.warning("{} violates the foreign key {}. Answered with 409", _describe_request(request), constraint)
    return JSONResponse(status_code=409, content={"detail": "The request conflicts with other data"})


async def stale_data_error_handler(request: Request, exc: StaleDataError) -> Response:
    """
    Answer 409 when the row that a request changes is gone and nobody caught the error, and log a warning.

    Another transaction has deleted it since the request read it. For a model with a version (``version_id_col``) it may
    also have changed it. The warning has what SQLAlchemy says, with the name of the table.

    A handler that the application has registered for a wider class, such as `SQLAlchemyError`, answers in the place of
    this one.
    """
    if handler := _handler_of_the_application(request, exc, stale_data_error_handler):
        return await handler(request, exc)
    logger.warning("Stale data in {}: {} Answered with 409", _describe_request(request), exc)
    return JSONResponse(status_code=409, content={"detail": "The data has changed meanwhile, read it again"})
