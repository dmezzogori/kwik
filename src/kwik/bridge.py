"""
Use kwik's async API from the functions that a library calls back synchronously inside an async request.

Some libraries take hooks from the application and call them as plain functions, also when the request that uses the
library is async. Such a hook cannot ``await``. Run the call into the library with ``call_sync``, and its hooks can use
``session`` and ``wait``::

    class Hooks:
        def __init__(self, context: NoUserCtx) -> None:
            self.context = context

        def known(self, email: str) -> bool:
            return wait(crud_users.get_by_email(email=email, context=self.context)) is not None

    allowed = await call_sync(context.session, library.sign_in, Hooks(context), email)

Hooks that all requests share find the async session with ``async_session(session())``, where ``async_session`` is
SQLAlchemy's (``sqlalchemy.ext.asyncio``).

What runs in the bridge runs on the event loop:

- A blocking call stops every request of the process. Give it to a worker thread:
  ``wait(run_blocking(fn, ...))``, with ``run_blocking`` from ``kwik.concurrency``. ``fn`` must not use the session.
- Reading an attribute or a relationship that is not loaded yet runs its query, as in any ``run_sync`` block. A
  relationship mapped with ``lazy="raise"`` still raises.
- On a loop with an eager task factory (``asyncio.eager_task_factory``), create a task that uses the async API inside a
  coroutine given to ``wait``, not in the sync function itself: there SQLAlchemy can swap the results of the two, or
  fail.

Functions:
    call_sync: Runs a sync function in the bridge, on a session, and awaits its result.
    session: Returns the sync view of that session.
    wait: Runs a coroutine to its end and returns its result.
"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, NoReturn

from greenlet import getcurrent
from sqlalchemy.util import await_

from kwik.database import _session_itself

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from greenlet import greenlet
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.orm import Session

__all__ = ["call_sync", "session", "wait"]


@dataclass(frozen=True, slots=True)
class _Call:
    """A running ``call_sync``: the sync view of its session, and the greenlet and the task its function runs in."""

    session: Session
    greenlet: greenlet
    task: asyncio.Task[object] | None


# The innermost `call_sync`. Coroutines run by `wait` share the context of the function, so they see it too.
_innermost: ContextVar[_Call | None] = ContextVar("kwik_bridge_call", default=None)


async def call_sync[**P, T](session: AsyncSession, fn: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs) -> T:
    """
    Run the sync function ``fn(*args, **kwargs)`` so that it can use ``session()`` and ``wait()``.

    ``fn``, and everything it calls, runs on the event loop through ``session.run_sync``. An exception it raises
    propagates. Calls can be nested, on the same session or on another one: a function in the bridge runs
    ``wait(call_sync(other_session, other_fn))``, and gets its own session back afterwards. Several tasks can be in the
    bridge at the same time, each with a session of its own.

    Parameters
    ----------
    session : AsyncSession
        The session ``session()`` gives the sync view of.
    fn : Callable
        The sync function, usually the entry point of the library.
    *args, **kwargs
        Arguments for ``fn``. The session is not one of them.

    Returns
    -------
    T
        What ``fn`` returned.

    """

    def run(sync_session: Session) -> T:
        call = _Call(session=sync_session, greenlet=getcurrent(), task=asyncio.current_task())
        token = _innermost.set(call)
        try:
            return fn(*args, **kwargs)
        finally:
            _innermost.reset(token)

    return await _session_itself(session).run_sync(run)


def session() -> Session:
    """
    Return the sync view of the session given to the innermost ``call_sync``.

    It shares its state and its transaction with the async session: what one adds, the other flushes and commits.

    Raises
    ------
    RuntimeError
        Outside ``call_sync``, also in a task that was started inside it and is still running after it returned.

    """
    call = _innermost.get()
    if call is None or call.greenlet.dead:
        msg = "kwik.bridge.session() works only while kwik.bridge.call_sync() runs"
        raise RuntimeError(msg)
    return call.session


def wait[T](awaitable: Awaitable[T]) -> T:
    """
    Run ``awaitable`` to its end on the event loop and return its result, or raise its exception.

    The other tasks of the loop run meanwhile. The coroutine can use the async session, and can ``await`` another
    ``call_sync``; it cannot call ``wait``, since it can ``await``.

    Parameters
    ----------
    awaitable : Awaitable
        Usually a coroutine. When ``wait`` refuses to run it, the coroutine is closed.

    Returns
    -------
    T
        The result of ``awaitable``.

    Raises
    ------
    RuntimeError
        When the caller is not a sync function run by ``call_sync``, or when the session given to the innermost
        ``call_sync`` is flushing: the handlers of its flush events cannot wait. When the function itself flushes the
        sync view of another session, the handlers of that flush can.

    """
    call = _innermost.get()
    if call is None:
        _refuse(awaitable, "kwik.bridge.wait() works only in a sync function run by kwik.bridge.call_sync()")
    # SQLAlchemy has no public flag for this, and its events do not delimit a flush: a `before_flush` handler of the
    # `Session` class runs before any listener of the session, and a flush that a handler stops, or that finds nothing
    # to write, ends without an event. The flag is wrong in one case, for SQLAlchemy's own checks too: a legacy bulk
    # method (`bulk_insert_mappings` and the like) called in a flush handler clears it for the rest of that flush.
    if call.session._flushing:  # noqa: SLF001
        _refuse(awaitable, "kwik.bridge.wait() cannot run during a flush of the session")
    # The greenlet differs in a coroutine run by `wait`, in the handlers of a flush such a coroutine awaits, in a worker
    # thread and in another task. Only the task differs in the first step of a task that the function creates on a loop
    # with an eager task factory, since that step runs inside the call that creates it.
    if getcurrent() is not call.greenlet or asyncio.current_task() is not call.task:
        _refuse(
            awaitable,
            "kwik.bridge.wait() works only in the sync function run by kwik.bridge.call_sync(), "
            "not in the coroutines, tasks and threads it starts",
        )
    return await_(awaitable)


def _refuse(awaitable: Awaitable[object], reason: str) -> NoReturn:
    """Raise ``RuntimeError``, after closing a coroutine so that Python does not warn that it was never awaited."""
    if isinstance(awaitable, Coroutine):
        awaitable.close()
    raise RuntimeError(reason)
