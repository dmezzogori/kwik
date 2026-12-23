"""Exception handlers for FastAPI error responses."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from starlette.responses import JSONResponse

from kwik.logging import logger

from .base import KwikError

if TYPE_CHECKING:
    from fastapi import Request
    from sqlalchemy.exc import TimeoutError as PoolTimeoutError

RETRY_AFTER_SECONDS: Final[int] = 5
"""After how long a client that got no database connection is asked to come back."""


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


async def pool_timeout_handler(request: Request, exc: PoolTimeoutError) -> JSONResponse:
    """
    Answer 503 with ``Retry-After`` when a request waited in vain for a connection of the pool, and log one line.

    The server is not broken, so a client or a proxy may try again. The line gives the size of the pool and its timeout.
    """
    logger.error("No database connection for {}: {}. Answered with 503", _describe_request(request), exc.args[0])
    return JSONResponse(
        status_code=503,
        content={"detail": "The server is busy, try again later"},
        headers={"Retry-After": str(RETRY_AFTER_SECONDS)},
    )
