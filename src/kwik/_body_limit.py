"""
The limit for the bodies of all requests, which is that of Starlette.

When a header says that the body is too large, it answers 413 as soon as the application begins its own answer, and then
stops the application with an error that is raised where that sends. A stream sends in one task and looks in another one
whether the client is still there, which raises an error too. Starlette does not expect these two at the same time.

Without such a header it notices a body that is too large only while it is read. Where a stream has begun its answer by
then, the error comes out of the application, and `BodyLimitAnswerMiddleware` does what is left to do.
"""

from __future__ import annotations

from http import HTTPStatus
from typing import TYPE_CHECKING

import anyio
from starlette.exceptions import HTTPException
from starlette.middleware import body_limit
from starlette.middleware.body_limit import RequestBodyLimitMiddleware
from starlette.responses import JSONResponse

from kwik._routes import describe_request
from kwik.logging import logger

if TYPE_CHECKING:
    from collections.abc import Iterator

    from starlette.types import ASGIApp, Message, Receive, Scope, Send


class BodyLimitMiddleware(RequestBodyLimitMiddleware):
    """Answer 413 when a body is larger than `max_body_size` bytes."""

    def __init__(self, app: ASGIApp, *, max_body_size: int) -> None:
        """Wrap `app`."""
        super().__init__(_OneAnswer(app), max_body_size=max_body_size)


class _OneAnswer:
    """Gives the limiter one error of its own back, and lets it finish its answer."""

    def __init__(self, app: ASGIApp) -> None:
        """Wrap `app`."""
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Run the application."""
        # An interruption of the one that sends would leave the client without an answer.
        beginning = anyio.CancelScope()

        async def send_whole(message: Message) -> None:
            if message["type"] != "http.response.start":
                await send(message)
                return
            with beginning:
                await send(message)

        async def receive_and_tell() -> Message:
            try:
                return await receive()
            except HTTPException:
                beginning.shield = True
                raise

        try:
            await self.app(scope, receive_and_tell, send_whole)
        except ExceptionGroup as group:
            errors = list(errors_in(group))
            if not all(map(_is_of_the_limiter, errors)):
                raise
            # One that says that the answer is out goes first: there must not be a second answer.
            raise min(errors, key=lambda error: isinstance(error, HTTPException)) from group


class BodyLimitAnswerMiddleware:
    """
    Answers for the limiter when that thinks that the answer has begun.

    It stands outside of the compression, which holds the beginning of an answer back, and so knows whether the client
    has got something already.
    """

    def __init__(self, app: ASGIApp) -> None:
        """Wrap `app`."""
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Look at the errors that come out of the application."""
        has_begun = False

        async def send_and_note(message: Message) -> None:
            nonlocal has_begun
            has_begun = has_begun or message["type"] == "http.response.start"
            await send(message)

        try:
            await self.app(scope, receive, send_and_note)
            return  # noqa: TRY300 - what follows is for the errors
        except Exception as exc:
            if scope["type"] != "http" or not all(map(_comes_from_the_limiter, errors_in(exc))):
                raise
            if _has_answered(exc):
                # That of an application around this one.
                return
            if has_begun:
                # It is no error of the application, and the client decides how often it happens. The server closes the
                # connection, so the client knows that the answer is not whole.
                logger.warning(
                    "The body of {} was larger than the limit after the answer had begun", describe_request(scope)
                )
                return
        response = JSONResponse({"detail": "Content Too Large"}, HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
        await response(scope, receive, send)


def errors_in(exc: BaseException) -> Iterator[BaseException]:
    """Return an error, or those in a group, at any depth."""
    if not isinstance(exc, BaseExceptionGroup):
        yield exc
        return
    for each in exc.exceptions:
        yield from errors_in(each)


def _has_answered(exc: BaseException) -> bool:
    """Return whether one of the errors of the limiter says that its answer is out."""
    return any(_is_of_the_limiter(error) and not isinstance(error, HTTPException) for error in errors_in(exc))


def _comes_from_the_limiter(error: BaseException) -> bool:
    """Return whether an error is one of the limiter, or the one that Starlette makes of it in a begun answer."""
    return _is_of_the_limiter(error) or (isinstance(error, RuntimeError) and _is_of_the_limiter(error.__cause__))


def _is_of_the_limiter(error: BaseException | None) -> bool:
    """Return whether Starlette's limiter has raised an error. Its classes are private."""
    return type(error).__module__ == body_limit.__name__
