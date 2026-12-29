"""
The id of a request, and the answer to an error that nobody caught.

The middleware gives each request its id and notes in the log what goes wrong in it. The answer to such an error comes
from the application's handler for `Exception`, since Starlette calls that one outside every middleware: when the
telemetry of FastAPI has seen the error, and only if the application has no handler of its own.
"""

from __future__ import annotations

import re
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Final

from starlette.datastructures import MutableHeaders
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import JSONResponse

from kwik._routes import path_of_route
from kwik.logging import _is_request_id, bind_request_id, logger

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator, Mapping

    from fastapi import Request
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

# Where a request has its id, for the application and for an application of kwik inside this one.
_STATE_KEY: Final = "request_id"
# Where it says which error is in the log already.
_REPORTED_KEY: Final = "_kwik_reported"

_NOTE: Final = "request id: "
# A method that may go into the log. The client chooses it, and there are servers that take any.
_METHOD: Final = re.compile(r"[A-Z]{1,20}")

# The messages that begin an answer: also that of a WebSocket, which is accepted or refused with an answer.
_FIRST_MESSAGES: Final = {"http.response.start", "websocket.accept", "websocket.http.response.start"}


class RequestIdentityMiddleware:
    """
    Give each request an id, and send it back in `header`.

    The id is one that the state of the request has already, else that of the header, else a new one.
    """

    def __init__(self, app: ASGIApp, *, header: str) -> None:
        """Wrap `app`."""
        self.app = app
        self.header = header
        self._key = header.lower().encode("ascii")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Bind the id while the application answers."""
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        async def send_with_id(message: Message) -> None:
            if message["type"] in _FIRST_MESSAGES:
                message.setdefault("headers", [])
                MutableHeaders(scope=message)[self.header] = request_id
            await send(message)

        with bind_request_id(self._find_id(scope)) as request_id:
            scope.setdefault("state", {})[_STATE_KEY] = request_id
            try:
                await self.app(scope, receive, send_with_id)
            except Exception as exc:
                _report(scope, exc, request_id)
                raise

    def _find_id(self, scope: Scope) -> str | None:
        """Return the id that the request comes with, which may be malformed."""
        settled = scope.get("state", {}).get(_STATE_KEY)
        if _is_request_id(settled):
            return settled
        sent = [value.decode("latin-1") for name, value in scope["headers"] if name == self._key]
        return sent[0] if len(sent) == 1 else None


def make_error_handler(header: str, cors: Mapping[str, Any] | None) -> Callable[[Request, Exception], Awaitable[Any]]:
    """
    Return the handler for `Exception`, which answers with the id of the request in `header` and in the body.

    `cors` are the arguments of the application's `CORSMiddleware`, which is inside: without its headers a page of
    another origin could not even read that it was an error.
    """

    async def answer_unhandled_error(request: Request, exc: Exception) -> ASGIApp:
        """Answer an error that nobody caught, and log it if it comes from a middleware around the ids."""
        settled = request.scope.get("state", {}).get(_STATE_KEY)
        with bind_request_id(settled) as request_id:
            _report(request.scope, exc, request_id)
        content = {"detail": HTTPStatus.INTERNAL_SERVER_ERROR.phrase, "request_id": request_id}
        response: ASGIApp = JSONResponse(content, HTTPStatus.INTERNAL_SERVER_ERROR, headers={header: request_id})
        # The middleware would answer a preflight itself, and say that all is well.
        if cors is not None and "access-control-request-method" not in request.headers:
            response = CORSMiddleware(response, **cors)

        async def respond(scope: Scope, receive: Receive, send: Send) -> None:
            # The server writes the line of its access log while the answer goes out.
            with bind_request_id(request_id):
                await response(scope, receive, send)

        return respond

    return answer_unhandled_error


def _report(scope: Scope, exc: Exception, request_id: str) -> None:
    """Log an error that nobody caught, and note the id on it for the traceback, once for each request."""
    notes = [note for note in getattr(exc, "__notes__", ()) if isinstance(note, str)]
    has_id = any(note.startswith(_NOTE) for note in notes)
    state = scope.setdefault("state", {})
    # The error itself would refer to its traceback, whose frames refer to the state, so nothing of it would be freed
    # for a while. Its number may be that of an earlier one that is gone, but then it has no note.
    if has_id and state.get(_REPORTED_KEY) == id(exc):
        return
    state[_REPORTED_KEY] = id(exc)
    # The id of another request is there when several requests get the same object, as from a failure that is cached.
    # Set in the way of `object`, since a frozen dataclass refuses it.
    kept = [note for note in notes if not note.startswith(_NOTE)]
    object.__setattr__(exc, "__notes__", [*kept, f"{_NOTE}{request_id}"])
    logger.error("Unhandled {} in {} {}", _name_error(exc), _describe_method(scope), path_of_route(scope) or "-")


def _describe_method(scope: Scope) -> str:
    """Return the method of a request, if it may go into the log."""
    if scope["type"] == "websocket":
        return "WebSocket"
    method = scope["method"]
    return method if _METHOD.fullmatch(method) else "-"


def _name_error(exc: Exception) -> str:
    """Return the class of an error, or that of the errors in a group if they have one class."""
    names = {type(each).__name__ for each in _errors_in(exc)}
    return names.pop() if len(names) == 1 else type(exc).__name__


def _errors_in(exc: BaseException) -> Iterator[BaseException]:
    """Return an error, or those in a group, at any depth."""
    if not isinstance(exc, BaseExceptionGroup):
        yield exc
        return
    for each in exc.exceptions:
        yield from _errors_in(each)
