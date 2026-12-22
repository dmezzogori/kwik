"""
Run async kwik code from code that is not async: tasks of a task queue and scripts.

Classes:
    AsyncRunner: Runs coroutine functions, each call on an event loop of its own, and gives them database transactions.
"""

from __future__ import annotations

import asyncio
import contextvars
import sys
import threading
import weakref
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, NoReturn

import anyio.from_thread
from sqlalchemy import event
from sqlalchemy.pool import NullPool

from kwik.database import async_session_scope, create_async_engine, create_async_session
from kwik.logging import logger

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable

    from sqlalchemy.engine.interfaces import DBAPIConnection
    from sqlalchemy.ext.asyncio import AsyncEngine

    from kwik.database import KwikAsyncSession
    from kwik.settings import BaseKwikSettings

# How long an interrupted coroutine may take to clean up, in seconds, before its loop is closed all the same. Cancelling
# a statement on a server that does not answer takes psycopg up to 10 seconds, so the limit is above that.
CLEANUP_TIMEOUT = 15.0

# When set, `AsyncRunner.transaction` makes its sessions with this factory. The testing plugin's `task_runner` sets it.
_transaction_override: contextvars.ContextVar[Callable[[], KwikAsyncSession] | None] = contextvars.ContextVar(
    "kwik_transaction_override",
    default=None,
)


def _refuse_where_a_loop_runs() -> None:
    """Raise ``RuntimeError`` in a thread that runs an event loop or that AnyIO runs for one."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        msg = (
            "AsyncRunner.run starts an event loop, so it cannot be called where an event loop is running: "
            "await the coroutine function instead"
        )
        raise RuntimeError(msg)
    if _in_anyio_worker_thread():
        msg = (
            "AsyncRunner.run cannot be called in an AnyIO worker thread, which works for a running event loop: "
            "make the caller async and await the coroutine function instead"
        )
        raise RuntimeError(msg)


def _in_anyio_worker_thread() -> bool:
    """Return whether this is a thread of ``anyio.to_thread``, as for sync request handlers and ``run_blocking``."""
    try:
        anyio.from_thread.check_cancelled()
    except RuntimeError:
        return False
    except asyncio.CancelledError:
        # A worker thread whose caller was cancelled.
        return True
    return True


class _Run:
    """One call of ``AsyncRunner.run``: its main task, its engine and the exception that interrupted it."""

    def __init__(self) -> None:
        self.interruption: BaseException | None = None
        self._task: asyncio.Task[Any] | None = None
        self._engine: AsyncEngine | None = None
        self._connections: weakref.WeakSet[Any] = weakref.WeakSet()

    async def main[**P, T](self, coro_fn: Callable[P, Awaitable[T]], /, *args: P.args, **kwargs: P.kwargs) -> T:
        """Call and await ``coro_fn``, in the task that an interruption cancels."""
        self._task = asyncio.current_task()
        return await coro_fn(*args, **kwargs)

    def engine(self, make_settings: Callable[[], BaseKwikSettings]) -> AsyncEngine:
        """Return the engine of this run, created by the first call."""
        if self._engine is None:
            engine = create_async_engine(make_settings(), poolclass=NullPool)
            # Not a method: SQLAlchemy keeps the listener as long as a connection is out, and with it an abandoned task.
            connections = self._connections

            def remember(dbapi_connection: DBAPIConnection, _record: object) -> None:
                connections.add(dbapi_connection.driver_connection)

            event.listen(engine.sync_engine, "connect", remember)
            self._engine = engine
        return self._engine

    def interrupt(self, loop: asyncio.AbstractEventLoop, exception: BaseException) -> None:
        """
        Record the exception that ``run`` raises, and limit how long the loop may still run.

        The limit is needed because the exception may have hit asyncio between a result and the task waiting for it.
        That task is never woken up again, not even by its cancellation, so waiting for its end would never return.
        """
        self.interruption = exception
        loop.call_later(CLEANUP_TIMEOUT, self._abandon, loop)

    def _abandon(self, loop: asyncio.AbstractEventLoop) -> None:
        """Stop the loop now, and again each time ``asyncio.Runner`` starts it to close it."""
        loop.stop()
        loop.call_soon(self._abandon, loop)

    def on_loop_report(self, loop: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
        """
        Interrupt the run when a loop callback raised; leave every other report to asyncio.

        asyncio only logs what a callback raises, so an exception that a signal handler raises there would be lost. The
        other reports, such as a failed task that nobody awaited, have no ``handle`` and cancel nothing.
        """
        if "handle" not in context or "exception" not in context:
            loop.default_exception_handler(context)
            return
        if self.interruption is None:
            self.interrupt(loop, context["exception"])
            if self._task is not None:
                self._task.cancel()
        else:
            loop.default_exception_handler(context)
        if self._task is None or self._task.done():
            # The callback that raised may be the one that stops the loop at the end of the task.
            loop.stop()

    def on_exit(self, loop: asyncio.AbstractEventLoop, exception: BaseException) -> None:
        """Take an exception that left the loop before the end of the main task as an interruption."""
        if self.interruption is None and (self._task is None or not self._task.done()):
            self.interrupt(loop, exception)

    def close(self) -> None:
        """Dispose of the engine once the loop is closed, and close the connections of an abandoned coroutine."""
        if self._task is not None and not self._task.done():
            logger.error("An interrupted coroutine did not finish its clean-up and was abandoned")
        for connection in list(self._connections):
            # Without a loop only the socket can be closed; the server then rolls back. Does nothing if it is closed.
            connection.pgconn.finish()
        if self._engine is not None:
            # Its pool holds no connections, so this needs no loop.
            self._engine.sync_engine.dispose()


class AsyncRunner:
    """
    Run coroutine functions from code that is not async, such as the tasks of a task queue and scripts.

    An application makes one runner, usually at module level, and shares it::

        runner = AsyncRunner(Settings)

        async def _archive(shelf_id: int) -> None:
            async with runner.transaction() as session:
                ...

        @queue.task
        def archive(shelf_id: int) -> None:
            runner.run(_archive, shelf_id)

    Calls of `run` share only the settings: each has its own event loop and its own engine, so several threads may call
    `run` at the same time.

    Parameters
    ----------
    settings_factory : Callable[[], BaseKwikSettings]
        Returns the settings with the database to connect to, for example the settings class itself. The first
        `transaction` that needs them calls it, and its value is kept for the life of the runner. If it raises, the
        next `transaction` calls it again.

    """

    def __init__(self, settings_factory: Callable[[], BaseKwikSettings]) -> None:
        """Keep the factory; nothing is called or connected yet."""
        self._settings_factory = settings_factory
        self._settings: BaseKwikSettings | None = None
        self._settings_lock = threading.Lock()
        # Its attribute `run` is the `_Run` that is active in the thread that reads it.
        self._active = threading.local()

    def _get_settings(self) -> BaseKwikSettings:
        """Return the settings, made by the first call."""
        with self._settings_lock:
            if self._settings is None:
                self._settings = self._settings_factory()
            return self._settings

    def run[**P, T](self, coro_fn: Callable[P, Awaitable[T]], /, *args: P.args, **kwargs: P.kwargs) -> T:
        """
        Run ``coro_fn(*args, **kwargs)`` on a new event loop and return its result.

        As with ``asyncio.run``, the coroutine runs in the calling thread and in a copy of the caller's context
        variables, tasks it leaves behind are cancelled when it ends, and the loop is closed.

        An exception that a signal handler raises, such as the soft time limit of a task queue, interrupts the
        coroutine while it waits: the coroutine is cancelled, its open transaction is rolled back, and `run` raises the
        exception. An exception raised by a callback of the loop does the same. The error of a task nobody awaits does
        not; it is only logged. If the interrupted coroutine has not ended after `CLEANUP_TIMEOUT` seconds, the loop
        is closed all the same, and the server rolls back what its connections had open.

        A signal handler can also raise inside the coroutine's own code, or that of a library it calls. The exception
        then goes through that code like any other, which may catch it or raise another one in its place.

        Parameters
        ----------
        coro_fn : Callable
            The coroutine function.
        *args, **kwargs
            Arguments for ``coro_fn``.

        Returns
        -------
        T
            What the coroutine returned.

        Raises
        ------
        RuntimeError
            When an event loop is running in this thread, or this is an AnyIO worker thread, where FastAPI runs sync
            request handlers. ``coro_fn`` is not called.

        """
        _refuse_where_a_loop_runs()
        current = self._active.run = _Run()
        try:
            with asyncio.Runner() as loop_runner:
                loop = loop_runner.get_loop()
                loop.set_exception_handler(current.on_loop_report)
                try:
                    return loop_runner.run(
                        current.main(coro_fn, *args, **kwargs),
                        context=contextvars.copy_context(),
                    )
                except BaseException as error:
                    current.on_exit(loop, error)
                    raise
        finally:
            del self._active.run
            current.close()
            if current.interruption is not None:
                raise current.interruption

    @asynccontextmanager
    async def transaction(self, *, commit: bool = True) -> AsyncGenerator[KwikAsyncSession, None]:
        """
        Give the coroutine that `run` drives a session, and commit it when the block completes.

        An exception, cancellation included, rolls back, and so does the end of the block when ``commit`` is false. The
        session is a ``KwikAsyncSession``, so its commits run the callbacks registered with ``after_commit``. Each
        block has a connection of its own, closed at its end. The blocks of one `run` share an engine without a pool,
        which is created for the first of them and passed to the callbacks of ``on_engine_created``.

        In a test that uses the ``task_runner`` fixture the session is on the test's connection instead, in every
        runner and also outside `run`.

        Raises
        ------
        RuntimeError
            Outside a coroutine that `run` of this runner drives, unless the test uses ``task_runner``.

        """
        make_session = _transaction_override.get()
        if make_session is not None:
            session = make_session()
        else:
            current: _Run | None = getattr(self._active, "run", None)
            if current is None:
                msg = (
                    "AsyncRunner.transaction needs a coroutine started with run() of the same runner; "
                    "a test that awaits the coroutine itself needs the task_runner fixture"
                )
                raise RuntimeError(msg)
            session = create_async_session(current.engine(self._get_settings))
        async with async_session_scope(session=session, commit=commit):
            yield session

    def script(self, main_fn: Callable[[], Awaitable[int | None]]) -> NoReturn:
        """
        Run ``main_fn`` and exit the process with the status it returns, where ``None`` means success.

        For the module-level code of a script::

            if __name__ == "__main__":
                runner.script(main)
        """
        sys.exit(self.run(main_fn))


__all__ = ["AsyncRunner"]
