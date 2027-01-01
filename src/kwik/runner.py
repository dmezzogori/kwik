"""
Run async kwik code from code that is not async: tasks of a task queue and scripts.

Classes:
    AsyncRunner: Runs coroutine functions, each call on an event loop of its own, and gives them database transactions.
"""

import asyncio
import contextvars
import os
import signal
import sys
import threading
import weakref
from contextlib import asynccontextmanager, contextmanager
from typing import TYPE_CHECKING, Any, Final, NoReturn

import anyio.from_thread
from psycopg.errors import DatabaseError, InsufficientPrivilege, InvalidParameterValue
from psycopg.pq import TransactionStatus
from sqlalchemy import event
from sqlalchemy.pool import NullPool

from kwik._callables import describe_callable
from kwik._state import note_running
from kwik.core.password_policy import configure_password_policy
from kwik.database import async_session_scope, create_async_engine, create_async_session
from kwik.logging import logger
from kwik.models import check_models
from kwik.settings import _is_what_use_settings_returns, _require_settings, _settings_to_keep, _SettingsSource

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
    from types import FrameType

    from sqlalchemy.engine.interfaces import DBAPIConnection
    from sqlalchemy.ext.asyncio import AsyncEngine

    from kwik.database import KwikAsyncSession
    from kwik.settings import BaseKwikSettings

    type _SignalHandler = Callable[[int, FrameType | None], Any]

# How long the loop of an interrupted coroutine may still run, in seconds, before it is closed all the same. The limit
# covers all that closing the loop waits for: the clean-up of the coroutine and of the tasks it left behind, and the
# threads of `asyncio.to_thread`, which then go on by themselves. Cancelling a statement on a server that does not
# answer takes psycopg up to 10 seconds, so the limit is above that. Without an interruption there is no limit.
CLEANUP_TIMEOUT = 15.0

# How often the server looks, in seconds, whether the client of a running statement is still there.
CLIENT_CHECK_INTERVAL = 10.0
# The parameter of PostgreSQL for it, from version 14 on.
_CLIENT_CHECK = "client_connection_check_interval"

# The exceptions that end the process, not only the task.
_EXITS = (SystemExit, KeyboardInterrupt)

# The second half of the errors that `AsyncRunner.run` raises where it refuses to work.
_INSTEAD_OF_RUN = (
    "await the coroutine function instead. If it uses transaction(), which works only in a coroutine started with "
    "run(), let it take its session as a parameter; a test that awaits it uses the task_runner fixture"
)

# For the error of a runner that has no settings: who has none, and how to give them.
_WITHOUT_SETTINGS: Final = ("AsyncRunner", "AsyncRunner(Settings)")

# When set, `AsyncRunner.transaction` makes its sessions with this factory; see `_override_transactions`.
_transaction_override: contextvars.ContextVar[Callable[[], KwikAsyncSession] | None] = contextvars.ContextVar(
    "kwik_transaction_override",
    default=None,
)
# Set while `_transaction_override` is, for the threads that do not see it: a new thread starts with an empty context.
_is_overridden = threading.Event()


@contextmanager
def _override_transactions(make_session: Callable[[], KwikAsyncSession]) -> Generator[None]:
    """
    Make `AsyncRunner.transaction` use ``make_session`` in this context, and refuse to work in the others.

    For the ``task_runner`` fixture of the testing plugin.
    """
    token = _transaction_override.set(make_session)
    _is_overridden.set()
    try:
        yield
    finally:
        _is_overridden.clear()
        _transaction_override.reset(token)


def _refuse_where_a_loop_runs() -> None:
    """Raise ``RuntimeError`` in a thread that runs an event loop or that AnyIO runs for one."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        msg = (
            "AsyncRunner.run starts an event loop, so it cannot be called where an event loop is running: "
            f"{_INSTEAD_OF_RUN}"
        )
        raise RuntimeError(msg)
    if _in_anyio_worker_thread():
        msg = (
            "AsyncRunner.run cannot be called in an AnyIO worker thread, which works for a running event loop: "
            f"make the caller async and {_INSTEAD_OF_RUN}"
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


class _ClientCheck:
    """
    Lets the server end a statement whose client is gone, on each connection of a runner.

    The server drops a request to cancel that arrives before it has read the statement, and a process that is killed
    sends none. It would go on with the statement, and hold the locks of its transaction, until the statement ends.

    Behind PgBouncer in the mode ``transaction`` the setting stays on the connection to the server that PgBouncer gave
    the statement. Other clients use that one later, and a transaction of the run may get another one, without it. There
    only a value of the role, the database or the server is on all of them.
    """

    def __init__(self) -> None:
        self._is_refused = False

    def ask(self, connection: DBAPIConnection) -> None:
        """
        Set the interval of the check on a new connection, unless the server has one.

        It takes one round trip, and is committed by itself: a rollback does not undo it, and no transaction stays
        open. PostgreSQL before version 14 does not know the parameter, and the statement then does nothing. On a system
        that cannot do the check, such as Windows, the server refuses the value, and a server can deny the role the use
        of `set_config`. It logs either as an error, so it is not asked again. After any other error this connection has
        no check.

        A connection that is in a transaction gets none either. A listener on the class `Engine` or `Pool`, which comes
        before kwik's, can have begun one, and an error of the statement would abort it.
        """
        driver_connection = connection.driver_connection
        if self._is_refused or driver_connection.info.transaction_status != TransactionStatus.IDLE:
            return
        autocommit = connection.autocommit
        connection.autocommit = True
        cursor = connection.cursor()
        try:
            cursor.execute(
                f"SELECT set_config('{_CLIENT_CHECK}', '{round(CLIENT_CHECK_INTERVAL * 1000)}', false) "
                f"WHERE current_setting('{_CLIENT_CHECK}', true) = '0'"
            )
        except (InvalidParameterValue, InsufficientPrivilege) as error:
            self._is_refused = True
            logger.debug(
                "The server refuses {}, so it does not look for clients that are gone: {}", _CLIENT_CHECK, error
            )
        except DatabaseError:
            if driver_connection.closed:
                raise
        finally:
            cursor.close()
        connection.autocommit = autocommit


class _SignalWrapper:
    """What a run installs in place of a signal handler."""

    def __init__(self, run: _Run, handler: _SignalHandler, installed: _SignalHandler) -> None:
        self.run = run
        self.handler = handler
        # What the run found, and puts back: the handler, or the wrapper of the run that a handler made this one in.
        self.installed = installed

    def __call__(self, signum: int, frame: FrameType | None) -> None:
        """Call the handler; what it raises interrupts the run."""
        self.run.on_signal(self.handler, signum, frame)


class _Run:
    """One call of ``AsyncRunner.run``: its loop, its main task, its engine and the exception that interrupted it."""

    def __init__(self, settings: _SettingsSource | None) -> None:
        # What makes the settings of the run, or None for those of the process.
        self._settings = settings
        self.interruption: BaseException | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task[Any] | None = None
        self._process = os.getpid()
        # The signal handlers are back; a wrapper that is still called was kept by other code.
        self.is_over = False
        # The loop has ended the main task and runs only to be closed.
        self._is_closing = False
        self._has_limit = False
        self._is_cut_short = False
        self._engine: AsyncEngine | None = None
        self._connections: weakref.WeakSet[Any] = weakref.WeakSet()

    @contextmanager
    def signal_handlers(self) -> Generator[None]:
        """
        Wrap the signal handlers so that what they raise interrupts the run; does nothing outside the main thread.

        Python calls a handler between any two instructions of the main thread. An exception raised there, in the
        middle of asyncio or of the database driver, can leave a lock held or a task that nothing wakes up again.
        """
        if threading.current_thread() is not threading.main_thread():
            yield
            return
        wrappers: dict[int, _SignalWrapper] = {}
        try:
            self._wrap_handlers(wrappers)
            yield
        finally:
            try:
                self._put_back(wrappers)
            finally:
                # Also when a handler that is back raises just as `_put_back` returns.
                self.is_over = True

    def _wrap_handlers(self, wrappers: dict[int, _SignalWrapper]) -> None:
        """
        Install a wrapper for each signal handler, and add it to ``wrappers``.

        This loop and the one of `_restore_handlers` are called inside a ``try`` instead of being written there. A
        signal handler can run in the jump back to the top of a loop, which the compiled code can leave out of the
        ``try`` around the loop: what the handler raises there skips the ``finally``.
        """
        for signum in signal.valid_signals():
            handler = installed = signal.getsignal(signum)
            if isinstance(installed, _SignalWrapper):
                handler = installed.handler
                if installed.run.is_over:
                    # Other code took it during that run and has put it back since.
                    installed = handler
            if callable(handler):
                wrappers[signum] = _SignalWrapper(self, handler, installed)
                signal.signal(signum, wrappers[signum])

    @staticmethod
    def _restore_handlers(wrappers: dict[int, _SignalWrapper]) -> None:
        """Put back what each wrapper replaced, where the wrapper is still installed."""
        for signum, wrapper in wrappers.items():
            if signal.getsignal(signum) is wrapper:
                signal.signal(signum, wrapper.installed)

    def _put_back(self, wrappers: dict[int, _SignalWrapper]) -> None:
        """Restore the handlers, going on when one that is back already raises."""
        while True:
            try:
                self._restore_handlers(wrappers)
            except BaseException as error:  # noqa: BLE001 - `run` raises it
                # From a handler that is already back.
                self.record(error)
            else:
                return

    def on_signal(self, handler: _SignalHandler, signum: int, frame: FrameType | None) -> None:
        """Call the wrapped ``handler``, and interrupt the run with what it raises."""
        try:
            handler(signum, frame)
        except BaseException as error:
            if self.is_over or os.getpid() != self._process:
                # Nothing is left to interrupt, or it is in the parent of this process.
                raise
            is_cleaning_up = self.interruption is not None
            self._interrupt(error)
            if is_cleaning_up and isinstance(error, KeyboardInterrupt):
                # As with ``asyncio.run``, Ctrl-C does not wait for a clean-up that has already begun.
                raise

    def record(self, exception: BaseException) -> BaseException | None:
        """
        Keep the exception for ``run`` to raise, and return the one that it will not raise, if any.

        The first exception counts, except that one that ends the process replaces one that does not. Of two that end
        the process, the second changes nothing and is not returned.
        """
        earlier = self.interruption
        if isinstance(exception, _EXITS):
            if isinstance(earlier, _EXITS):
                return None
        elif earlier is not None:
            return exception if exception is not earlier else None
        self.interruption = exception
        return earlier

    def _interrupt(self, exception: BaseException) -> None:
        """
        Record the exception, cancel the main task if this is the first one, and limit how long the loop still runs.

        It can be called by a signal handler, in the middle of any code of the loop, so it leaves all but the
        cancellation to a callback. ``call_soon_threadsafe`` also wakes the loop.
        """
        is_first = self.interruption is None
        dropped = self.record(exception)
        if is_first and self._task is not None:
            self._task.cancel()
        if self._loop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._after_interruption, self._loop, dropped)

    def _after_interruption(self, loop: asyncio.AbstractEventLoop, dropped: BaseException | None) -> None:
        """
        Start the limit on the clean-up, and log the exception that ``run`` will not raise.

        Without the limit ``run`` might never return. The coroutine may ignore its cancellation. An exception that no
        wrapper caught, from a handler installed during the run, may also have hit asyncio between a result and the
        task waiting for it, and that task is never woken up again, not even by its cancellation.
        """
        if not self._has_limit:
            self._has_limit = True
            loop.call_later(CLEANUP_TIMEOUT, self._cut_short, loop)
        if dropped is not None:
            loop.default_exception_handler(
                {"message": "Another exception interrupted a coroutine that was cleaning up", "exception": dropped},
            )

    def _cut_short(self, loop: asyncio.AbstractEventLoop) -> None:
        """Stop the loop now, and again each time ``asyncio.Runner`` starts it to close it."""
        self._is_cut_short = True
        loop.stop()
        loop.call_soon(self._cut_short, loop)

    def _on_loop_report(self, loop: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
        """
        Interrupt the run when a loop callback raised; leave every other report to asyncio.

        asyncio only logs what a callback raises, and an exception of a signal handler installed during the run would
        be lost there. The other reports, such as a failed task that nobody awaited, have no ``handle`` and cancel
        nothing.
        """
        if "handle" not in context or "exception" not in context:
            loop.default_exception_handler(context)
            return
        if self.interruption is None:
            self._interrupt(context["exception"])
        else:
            loop.default_exception_handler(context)
        if not self._is_closing and self._task is not None and self._task.done():
            # The callback that raised may be the one that stops the loop at the end of the main task.
            loop.stop()

    async def _main[**P, T](self, coro_fn: Callable[P, Awaitable[T]], /, *args: P.args, **kwargs: P.kwargs) -> T:
        """Call and await ``coro_fn``, in the task that an interruption cancels."""
        self._task = asyncio.current_task()
        if self.interruption is not None:
            # A signal came before the loop ran.
            raise self.interruption
        return await coro_fn(*args, **kwargs)

    def drive[**P, T](self, coro_fn: Callable[P, Awaitable[T]], /, *args: P.args, **kwargs: P.kwargs) -> T:
        """Run ``coro_fn(*args, **kwargs)`` on a new loop, then close the loop and what the run opened."""
        try:
            # Also without settings of its own: a request in which this runs has those of its application.
            context = contextvars.copy_context()
            context.run(note_running, self._settings)
            with asyncio.Runner() as loop_runner:
                self._loop = loop_runner.get_loop()
                self._loop.set_exception_handler(self._on_loop_report)
                try:
                    return loop_runner.run(
                        self._main(coro_fn, *args, **kwargs),
                        context=context,
                    )
                except BaseException as error:
                    if not self._is_cut_short and (self._task is None or not self._task.done()):
                        # It left the loop, not the coroutine. After the limit it is only asyncio's error for a loop
                        # that was stopped.
                        self._interrupt(error)
                    raise
                finally:
                    self._is_closing = True
        finally:
            self._close()

    def engine(self, make_settings: Callable[[], BaseKwikSettings], client_check: _ClientCheck) -> AsyncEngine:
        """Return the engine of this run, created by the first call."""
        if self._engine is None:
            engine = create_async_engine(make_settings(), poolclass=NullPool)
            # Not a method: SQLAlchemy keeps the listener as long as a connection is out, and with it an abandoned task.
            connections = self._connections

            def prepare(dbapi_connection: DBAPIConnection, _record: object) -> None:
                connections.add(dbapi_connection.driver_connection)
                client_check.ask(dbapi_connection)

            # Before the listeners that the application puts on the engine, whose own interval then counts.
            event.listen(engine.sync_engine, "connect", prepare, insert=True)
            self._engine = engine
        return self._engine

    def _close(self) -> None:
        """Dispose of the engine once the loop is closed, and close the connections that abandoned tasks still hold."""
        if self._is_cut_short or (self._task is not None and not self._task.done()):
            logger.error("The clean-up after an interruption was cut short; tasks or threads were abandoned")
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
    settings_factory : Callable[[], BaseKwikSettings], optional
        Returns the settings with the database to connect to, for example the settings class itself. The first
        `transaction` that needs them calls it, and its value is kept for the life of the runner. If it raises, the
        next `transaction` calls it again. In a run of this runner the object of `kwik.settings.use_settings` has these
        settings too. Without a factory the runner has the settings that `use_settings` was given, read by each run, so
        that `kwik.testing.using` counts for it.

    Raises
    ------
    TypeError
        When ``settings_factory`` is not callable, as an instance of the settings, or when there is none and nobody has
        called ``use_settings``.

    """

    def __init__(self, settings_factory: Callable[[], BaseKwikSettings] | None = None) -> None:
        """Keep the factory; nothing is called or connected yet."""
        if settings_factory is None or _is_what_use_settings_returns(settings_factory):
            _require_settings(*_WITHOUT_SETTINGS)
            self._source = None
        elif callable(settings_factory):
            self._source = _SettingsSource(settings_factory)
        else:
            msg = (
                "AsyncRunner needs a callable that returns the settings, such as the settings class, "
                f"not an instance of {describe_callable(settings_factory.__class__)}"
            )
            raise TypeError(msg)
        # Those whose rule for passwords this runner has let count, so that it does so once.
        self._configured_for: BaseKwikSettings | None = None
        self._client_check = _ClientCheck()
        # Its attribute `run` is the `_Run` that is active in the thread that reads it, or None after the first one.
        self._active = threading.local()

    def _get_settings(self) -> BaseKwikSettings:
        """Return the settings of the factory, made by the first call, or else those of the process."""
        settings = _settings_to_keep(None, *_WITHOUT_SETTINGS) if self._source is None else self._source.get()
        if settings is not self._configured_for:
            # As `Kwik` does for a server: a worker or a script may have none.
            configure_password_policy(min_length=settings.PASSWORD_MIN_LENGTH)
            self._configured_for = settings
        return settings

    def run[**P, T](self, coro_fn: Callable[P, Awaitable[T]], /, *args: P.args, **kwargs: P.kwargs) -> T:
        """
        Run ``coro_fn(*args, **kwargs)`` on a new event loop and return its result.

        As with ``asyncio.run``, the coroutine runs in the calling thread and in a copy of the caller's context
        variables, tasks it leaves behind are cancelled when it ends, and the loop is closed.

        An exception that a signal handler raises, such as the soft time limit of a task queue, interrupts the
        coroutine: it is cancelled, its open transaction is rolled back, and `run` raises the exception. So does an
        exception raised by a callback of the loop. The error of a task nobody awaits does not; it is only logged. If
        the coroutine, the tasks it left behind and the threads of ``asyncio.to_thread`` have not ended
        `CLEANUP_TIMEOUT` seconds after the interruption, the loop is closed all the same, and the server rolls back
        what the connections had open.

        What this means for a task with a time limit:

        - The coroutine is interrupted at its next ``await``, not at once: until then its sync code goes on. It sees
          ``asyncio.CancelledError``, not the exception. A task with long sync work needs a hard time limit as well.
        - Only a Ctrl-C that comes while the coroutine already cleans up is raised inside it, at once. In rare cases
          that breaks the clean-up, and `run` returns only at the limit.
        - A COMMIT already sent when the interruption comes may still take effect, without its ``after_commit``
          callbacks. A task that is retried after its time limit can therefore do its work twice.
        - The server is asked to cancel the statement that it works on. If the request is lost, the connection is
          closed, and PostgreSQL 14 and newer end the statement within `CLIENT_CHECK_INTERVAL` seconds after that, as
          they do when the process is killed. Until then the statement holds its locks.

        For this `run` wraps the signal handlers of the process while it works, if it is called in the main thread. A
        handler that the coroutine installs itself is not wrapped, and raises wherever the signal hits.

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
        ModelNotDeclaredError
            When the application has some of the classes `User`, `Role` and `Permission`, and not all of them.
            ``coro_fn`` is not called.

        """
        _refuse_where_a_loop_runs()
        check_models()
        current = _Run(self._source)
        try:
            with current.signal_handlers():
                # Not None when a signal handler called `run` during another run of this thread.
                outer = getattr(self._active, "run", None)
                self._active.run = current
                try:
                    return current.drive(coro_fn, *args, **kwargs)
                finally:
                    self._active.run = outer
        except BaseException as error:
            if current.interruption is not None:
                current.record(error)
            raise
        finally:
            if current.interruption is not None:
                raise current.interruption

    @asynccontextmanager
    async def transaction(self, *, commit: bool = True) -> AsyncGenerator[KwikAsyncSession]:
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
            Outside a coroutine that `run` of this runner drives, unless the test uses ``task_runner``. Code that an
            application awaits too takes its session as a parameter. Also in a thread that does not see the
            ``task_runner`` of the test.

        """
        make_session = _transaction_override.get()
        if make_session is not None:
            session = make_session()
        elif _is_overridden.is_set():
            msg = (
                "the test uses the task_runner fixture, but this thread does not see it and its transaction would be "
                "committed for real: run the task in the thread of the test"
            )
            raise RuntimeError(msg)
        else:
            current: _Run | None = getattr(self._active, "run", None)
            if current is None:
                msg = (
                    "AsyncRunner.transaction works only in a coroutine started with run() of the same runner. "
                    "Code that an application awaits too takes its session as a parameter; "
                    "a test that awaits the coroutine itself uses the task_runner fixture"
                )
                raise RuntimeError(msg)
            session = create_async_session(current.engine(self._get_settings, self._client_check))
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
