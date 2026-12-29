"""
The id of a request, and the answer to an error that nobody caught.

The middleware gives each request its id and notes in the log what goes wrong in it. The answer to such an error comes
from the application's handler for `Exception`, since Starlette calls that one outside every middleware: when the
telemetry of FastAPI has seen the error, and only if the application has no handler of its own.
"""

from __future__ import annotations

import contextlib
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Final

from starlette.datastructures import MutableHeaders
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import ClientDisconnect
from starlette.responses import JSONResponse
from starlette.websockets import WebSocketDisconnect

from kwik._body_limit import errors_in
from kwik._cache_header import cache_headers
from kwik._routes import describe_request
from kwik.logging import _is_request_id, bind_request_id, logger

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from fastapi import Request
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

# Where a request has its id, for the application and for an application of kwik inside this one.
_STATE_KEY: Final = "request_id"
# Where it says which error is in the log already.
_REPORTED_KEY: Final = "_kwik_reported"

_NOTE: Final = "request id: "

# What a route gets that waits for a client who is gone. That is no error of the application.
_CLIENT_HAS_LEFT: Final = (ClientDisconnect, WebSocketDisconnect)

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
        headers = {header: request_id, **cache_headers(request.scope)}
        response: ASGIApp = JSONResponse(content, HTTPStatus.INTERNAL_SERVER_ERROR, headers=headers)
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
    """
    Log an error that nobody caught, and note the id on it for the traceback, once for each request.

    Nothing that goes wrong here may take the place of that error.
    """
    state = scope.setdefault("state", {})
    # The error itself would refer to its traceback, whose frames refer to the state, so nothing of it would be freed
    # for a while. Its number may be that of an earlier one that is gone, but then it does not have the same notes.
    if state.get(_REPORTED_KEY) == (id(exc), _has_note(exc)):
        return
    with contextlib.suppress(Exception):
        _put_note(exc, request_id)
    state[_REPORTED_KEY] = (id(exc), _has_note(exc))
    has_left = all(isinstance(each, _CLIENT_HAS_LEFT) for each in errors_in(exc))
    logger.log(
        "INFO" if has_left else "ERROR",
        "Unhandled {} in {}",
        _name_error(exc),
        describe_request(scope),
    )


def _notes_of(exc: Exception) -> list[str]:
    """Return the notes of an error."""
    notes = getattr(exc, "__notes__", None)
    return [note for note in notes if isinstance(note, str)] if isinstance(notes, list) else []


def _has_note(exc: Exception) -> bool:
    """Return whether an error has the note with an id, of whichever request."""
    return any(note.startswith(_NOTE) for note in _notes_of(exc))


def _put_note(exc: Exception, request_id: str) -> None:
    """
    Note the id on an error.

    That of another request is there already when several requests get the same object, as from a failure that is
    cached. It is set in the way of `object`, since a frozen dataclass refuses it.
    """
    kept = [note for note in _notes_of(exc) if not note.startswith(_NOTE)]
    object.__setattr__(exc, "__notes__", [*kept, f"{_NOTE}{request_id}"])


def _name_error(exc: Exception) -> str:
    """Return the class of an error, or that of the errors in a group if they have one class."""
    names = {type(each).__name__ for each in errors_in(exc)}
    return names.pop() if len(names) == 1 else type(exc).__name__
