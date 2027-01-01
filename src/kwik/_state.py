"""
What belongs to the application that serves: the state of a request, and the settings of what runs now.

Whoever has a request or a WebSocket asks `state_of` for its state, and nothing else of kwik takes the state from the
application of a request. Code without one, as what reads the object of `use_settings`, goes by what runs now: an
application that serves, or a run of `kwik.runner.AsyncRunner`. `running` has that in a context variable, so tasks and
worker threads that are started from there have it too.
"""

from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol
from weakref import ref

from fastapi import FastAPI

if TYPE_CHECKING:
    from collections.abc import Generator
    from contextlib import AbstractContextManager

    from fastapi.requests import HTTPConnection
    from starlette.datastructures import State
    from starlette.types import Receive, Scope, Send

    from kwik.settings import BaseKwikSettings


def state_of(connection: HTTPConnection) -> State:
    """Return the state that a request or a WebSocket has: the settings, the sessions, the store and the limiters."""
    return connection.app.state


def settings_if_any(connection: HTTPConnection | None) -> BaseKwikSettings | None:
    """Return the settings in the state of a request, or None without them, without an application or a request."""
    if connection is None or getattr(connection.scope.get("app"), "state", None) is None:
        return None
    return getattr(state_of(connection), "settings", None)


class Running(Protocol):
    """Something that runs and has settings of its own."""

    def made(self) -> BaseKwikSettings | None:
        """Return its settings, or None when they are not made yet."""

    def kind(self) -> type | None:
        """Return the class of its settings, or None when only making them would tell."""

    def get(self) -> BaseKwikSettings:
        """Return its settings, and make them if they are not there."""


# What runs now. The innermost counts: an application that is mounted in another one, or a run that a request starts.
_running: ContextVar[Running | None] = ContextVar("kwik_running", default=None)

running_now = _running.get


def note_running(what: Running | None) -> None:
    """Note what runs in this context from now on. With None it has the settings of the process."""
    _running.set(what)


@contextmanager
def running(what: Running | None) -> Generator[None]:
    """Note what runs while the block does. With None it has the settings of the process."""
    token = _running.set(what)
    try:
        yield
    finally:
        _running.reset(token)


@dataclass(frozen=True, slots=True)
class _Serving:
    """An application of `Kwik` that serves, by the settings on its state."""

    # Weak: a task or a timer keeps the context that it was made in, and would keep the application with it.
    app: ref[FastAPI]
    made_with: BaseKwikSettings = field(repr=False)

    def made(self) -> BaseKwikSettings:
        """Return the settings on the state, else those that its `Kwik` was made with."""
        app = self.app()
        return self.made_with if app is None else getattr(app.state, "settings", self.made_with)

    def kind(self) -> type:
        """Return the class of these."""
        return type(self.made())

    def get(self) -> BaseKwikSettings:
        """Return the same as `made`: they are there before the application serves."""
        return self.made()


class ServedFastAPI(FastAPI):
    """
    The application that `kwik.applications.Kwik` makes, which notes that it serves as long as a call of it lasts.

    That is around all middlewares, for HTTP, a WebSocket and the lifespan.
    """

    # What its `Kwik` was made with. They count until the lifespan has put settings on the state, and after its end.
    made_with: BaseKwikSettings | None = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Serve one request, one WebSocket or the lifespan."""
        with serving(self):
            await super().__call__(scope, receive, send)


def serving(app: FastAPI) -> AbstractContextManager[None]:
    """
    Note that `app` serves while the block runs, if a `Kwik` has made it.

    `ServedFastAPI` does so itself. This is for what runs a part of an application without a call, as its lifespan.
    """
    settings = getattr(app, "made_with", None)
    return nullcontext() if settings is None else running(_Serving(ref(app), settings))
