"""
The limit for the bodies of all requests, which is that of Starlette.

When a header says that the body is too large, it answers 413 as soon as the application begins its own answer, and then
stops the application with an error that is raised where that sends. A stream sends in one task and looks in another one
whether the client is still there, which raises an error too. Starlette does not expect these two at the same time.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import anyio
from starlette.exceptions import HTTPException
from starlette.middleware import body_limit
from starlette.middleware.body_limit import RequestBodyLimitMiddleware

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


def errors_in(exc: BaseException) -> Iterator[BaseException]:
    """Return an error, or those in a group, at any depth."""
    if not isinstance(exc, BaseExceptionGroup):
        yield exc
        return
    for each in exc.exceptions:
        yield from errors_in(each)


def has_answered(exc: BaseException) -> bool:
    """Return whether an error only says that the limiter of an application around this one has sent its answer."""
    errors = list(errors_in(exc))
    return all(map(_is_of_the_limiter, errors)) and not all(isinstance(error, HTTPException) for error in errors)


def _is_of_the_limiter(error: BaseException) -> bool:
    """Return whether Starlette's limiter has raised an error. Its classes are private."""
    return type(error).__module__ == body_limit.__name__
