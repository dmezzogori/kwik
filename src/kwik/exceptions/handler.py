"""Exception handlers for FastAPI error responses."""

from __future__ import annotations

from typing import TYPE_CHECKING

from starlette.responses import JSONResponse

from kwik.logging import logger

if TYPE_CHECKING:
    from fastapi import Request

    from kwik.exceptions import KwikError


async def kwik_exception_handler(request: Request, exc: KwikError) -> JSONResponse:  # noqa: ARG001
    """Handle KwikException by returning JSON response with error details."""
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail},
        headers=exc.headers,
    )


async def value_error_handler(request: Request, exc: ValueError) -> JSONResponse:
    """
    Map a `ValueError` to a Bad Request JSON response.

    The message of a plain `ValueError` is sent to the client, so raise one only with text
    meant for the client. Subclasses (a pydantic `ValidationError`, a `UnicodeDecodeError`, a
    `json.JSONDecodeError`) describe internals and may quote the data that failed, so they get
    a generic message, and a warning in the log names the class of the error, the method and the path.
    """
    if type(exc) is ValueError:
        return JSONResponse(status_code=400, content={"detail": str(exc)})
    # Often a mistake of the server, such as a relationship that is not loaded. The message may quote data.
    logger.warning(
        "{} in {} {}: answered with 400 and no details",
        type(exc).__name__,
        # Starlette calls the handler for a WebSocket too, which has no method.
        request.scope.get("method", "WebSocket"),
        request.url.path,
    )
    return JSONResponse(status_code=400, content={"detail": "Invalid request"})
