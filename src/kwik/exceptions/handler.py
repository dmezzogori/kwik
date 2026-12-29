"""Exception handlers for FastAPI error responses."""

from __future__ import annotations

import math
from functools import partial
from typing import TYPE_CHECKING, Any, Final, cast

from fastapi.encoders import jsonable_encoder
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from sqlalchemy.exc import SQLAlchemyError
from starlette.responses import JSONResponse

from kwik._callables import is_coroutine_callable
from kwik.concurrency import run_blocking
from kwik.logging import logger

from .answers import (
    RETRY_AFTER_SECONDS,  # noqa: F401 - it was here until 2.8
    ErrorAnswer,
    answer_for,
)
from .base import KwikError

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from fastapi import Request
    from sqlalchemy.exc import IntegrityError, OperationalError
    from sqlalchemy.exc import TimeoutError as PoolTimeoutError
    from sqlalchemy.orm.exc import StaleDataError
    from starlette.responses import Response

    type AsyncHandler = Callable[[Request, Any], Awaitable[Response]]

# The key in the scope of a request that says that a handler of the application answers it now.
_HANDED_OVER: Final = "_kwik_handed_over"


def _describe_request(request: Request) -> str:
    """Return the method and the path of a request, or of a WebSocket, which has no method."""
    return f"{request.scope.get('method', 'WebSocket')} {request.url.path}"


def _sends_codes(request: Request | None) -> bool:
    """Return whether the application has asked for the codes of errors. One without the settings of kwik has not."""
    # A test of an application may call a handler without a request.
    app = request.scope.get("app") if request is not None else None
    settings = getattr(getattr(app, "state", None), "settings", None)
    return bool(getattr(settings, "ERROR_CODES", False))


def _respond(request: Request | None, answer: ErrorAnswer) -> JSONResponse:
    """Return the response of an answer, with its code if there is one and the application has asked for it."""
    content = {"detail": answer.detail}
    if answer.code is not None and _sends_codes(request):
        content["code"] = answer.code
    return JSONResponse(content, status_code=answer.status_code, headers=answer.headers)


async def kwik_exception_handler(request: Request, exc: KwikError) -> JSONResponse:
    """Handle KwikException by returning JSON response with error details."""
    # An application may have registered this for a class of its own that only looks like a `KwikError`.
    answer = answer_for(exc) or ErrorAnswer(exc.status_code, exc.detail, headers=exc.headers)
    return _respond(request, answer)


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


def _without_non_finite_numbers(value: object) -> object:
    """Return a value as JSON can have it: with a text in place of each number that is infinite or none."""
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, dict):
        return {key: _without_non_finite_numbers(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_without_non_finite_numbers(item) for item in value]
    return value


async def _invalid_request_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    """
    Answer an invalid request as FastAPI does, also one with a ``NaN`` or an infinite number.

    Python reads these in a JSON body, and FastAPI quotes them in its answer, which cannot have them.
    """
    errors = _without_non_finite_numbers(jsonable_encoder(exc.errors()))
    return await request_validation_exception_handler(request, RequestValidationError(cast("list[Any]", errors)))


def _handler_of_the_application(request: Request, exc: SQLAlchemyError, own: AsyncHandler) -> AsyncHandler | None:
    """
    Return the handler that the application has for a wider class than `own`, if Starlette has called `own` before it.

    Starlette calls the handler of the closest class. An application with one for `SQLAlchemyError` or `DBAPIError`
    answers these errors itself, so kwik leaves them to it. One for `Exception` is for what nobody else answers, and is
    not looked for.

    When the application has called `own`, there is none: `own` must not call back. It has a handler for the closest
    class then, or the request was handed over to the one for a wider class, which may pass on another error.
    """
    if request.scope.get(_HANDED_OVER, False):
        return None
    handlers = request.app.exception_handlers
    found = [handlers[each] for each in type(exc).__mro__ if issubclass(each, SQLAlchemyError) and each in handlers]
    closest, wider = found[:1], found[1:]
    if closest != [own] or not wider:
        return None
    return wider[0] if is_coroutine_callable(wider[0]) else partial(run_blocking, wider[0])


async def _answer[Error: SQLAlchemyError](
    request: Request, exc: Error, own: AsyncHandler, answer: Callable[[Request, Error], Response | None]
) -> Response:
    """
    Answer an error of the database for `own`, a handler of kwik, with what `answer` returns, or raise the error again.

    A handler that the application has for a wider class comes first. An error for which `answer` has None is raised
    again, as one that nobody caught. So is each on a WebSocket: once it is accepted it takes no HTTP response, and what
    would be sent then hides the error.
    """
    if handler := _handler_of_the_application(request, exc, own):
        request.scope[_HANDED_OVER] = True
        try:
            return await handler(request, exc)
        finally:
            del request.scope[_HANDED_OVER]
    response = None if request.scope["type"] == "websocket" else answer(request, exc)
    if response is None:
        raise exc
    return response


def _answer_no_connection(request: Request, answer: ErrorAnswer, reason: str) -> JSONResponse:
    """Answer a request that got no database connection, and log one line."""
    logger.error("No database connection for {}: {}. Answered with 503", _describe_request(request), reason)
    return _respond(request, answer)


async def pool_timeout_handler(request: Request, exc: PoolTimeoutError) -> JSONResponse:
    """
    Answer 503 with ``Retry-After`` when a request waited in vain for a connection of the pool, and log one line.

    The server is not broken, so a client or a proxy may try again. The line gives the size of the pool and its timeout.
    """
    return _answer_no_connection(request, cast("ErrorAnswer", answer_for(exc)), exc.args[0])


def _answer_operational_error(request: Request, exc: OperationalError) -> Response | None:
    """Answer an error of opening a connection; the text of libpq has several lines, and the log gets one."""
    answer = answer_for(exc)
    return None if answer is None else _answer_no_connection(request, answer, " ".join(str(exc.orig).split()))


async def operational_error_handler(request: Request, exc: OperationalError) -> Response:
    """
    Answer 503 with ``Retry-After`` when PostgreSQL refused the connection or could not be reached, and log one line.

    The line has what PostgreSQL or libpq said, which names the server, the user or the database, and no password. That
    text is all there is, in the language of the server: libpq gives no code for it. So a wrong password or a database
    that does not exist cannot be told from a server that is full, and gets the same answer.

    Any other `OperationalError` is raised again, as one that nobody caught: a connection that is lost during a
    statement or a commit leaves open whether the write took effect. So is each on a WebSocket. A handler that the
    application has registered for a wider class, such as `SQLAlchemyError`, answers in the place of this one, and may
    call it for what it does not answer itself.
    """
    return await _answer(request, exc, operational_error_handler, _answer_operational_error)


def _answer_integrity_error(request: Request, exc: IntegrityError) -> Response | None:
    """Answer a violated foreign key, and no other constraint."""
    answer = answer_for(exc)
    if answer is None:
        return None
    constraint = getattr(getattr(exc.orig, "diag", None), "constraint_name", None)
    logger.warning("{} violates the foreign key {}. Answered with 409", _describe_request(request), constraint)
    return _respond(request, answer)


async def integrity_error_handler(request: Request, exc: IntegrityError) -> Response:
    """
    Answer 409 when a statement or a commit violated a foreign key and nobody caught the error, and log a warning.

    The client wanted to delete a row that others refer to, or to refer to one that does not exist. It gets a text
    without names and values; the warning has the name of the constraint.

    Any other `IntegrityError` is raised again, as one that nobody caught, and so is each on a WebSocket. A handler that
    the application has registered for a wider class, such as `SQLAlchemyError`, answers in the place of this one, and
    may call it for what it does not answer itself.
    """
    return await _answer(request, exc, integrity_error_handler, _answer_integrity_error)


def _answer_stale_data(request: Request, exc: StaleDataError) -> Response:
    """Answer a change of a row that is gone."""
    logger.warning("Stale data in {}: {} Answered with 409", _describe_request(request), exc)
    return _respond(request, cast("ErrorAnswer", answer_for(exc)))


async def stale_data_error_handler(request: Request, exc: StaleDataError) -> Response:
    """
    Answer 409 when the row that a request changes is gone and nobody caught the error, and log a warning.

    Another transaction has deleted it since the request read it. For a model with a version (``version_id_col``) it may
    also have changed it. The warning has what SQLAlchemy says, with the name of the table.

    On a WebSocket the error is raised again. A handler that the application has registered for a wider class, such as
    `SQLAlchemyError`, answers in the place of this one, and may call it for what it does not answer itself.
    """
    return await _answer(request, exc, stale_data_error_handler, _answer_stale_data)
