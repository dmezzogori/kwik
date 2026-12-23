"""Exception handlers for FastAPI error responses."""

from __future__ import annotations

from typing import TYPE_CHECKING

from starlette.responses import JSONResponse

from kwik.logging import logger

from .base import KwikError

if TYPE_CHECKING:
    from fastapi import Request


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
        "{} in {} {}: answered with 400. kwik 3 will answer with 500: raise kwik.exceptions.BadRequestError if the "
        "request is wrong, and correct the code if it is not",
        type(exc).__name__,
        # Starlette calls the handler for a WebSocket too, which has no method.
        request.scope.get("method", "WebSocket"),
        request.url.path,
    )
    return JSONResponse(status_code=400, content={"detail": str(exc) if type(exc) is ValueError else "Invalid request"})
