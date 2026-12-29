"""
Tests for `AsyncRunner`, which runs async kwik code from task queues and scripts, and for the `task_runner` fixture.

The tests that call `run` are sync, as a task or a script is. Each test that commits for real writes one role, named by
the `role_name` fixture, which deletes it.

A time limit is a SIGALRM handler that raises, as the soft time limit of a task queue does. The tests choose where the
signal hits instead of relying on a delay: the code sends it to its own thread, and `exceed_limit_while_waiting` raises
only while the loop waits for I/O.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import dis
import gc
import inspect
import itertools
import os
import re
import signal
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any, NoReturn
from uuid import uuid4

import anyio
import anyio.from_thread
import psycopg
import pytest
from psycopg.pq import TransactionStatus
from sqlalchemy import delete, event, func, make_url, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.pool import NullPool, Pool

import kwik.runner
from kwik.concurrency import run_blocking
from kwik.database import KwikAsyncSession, after_commit, create_engine, on_engine_created
from kwik.models import Role
from kwik.runner import AsyncRunner
from tests.shared import marker_name
from tests.support import end_statement

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from types import CodeType, FrameType

    from sqlalchemy.engine import URL
    from sqlalchemy.engine.interfaces import DBAPIConnection
    from sqlalchemy.ext.asyncio import AsyncEngine

    from kwik.models import User
    from kwik.settings import BaseKwikSettings
    from kwik.testing.fixtures.factories import RoleFactory

type SignalHandler = Callable[[int, FrameType | None], object] | signal.Handlers
type SetSignalHandler = Callable[[int, SignalHandler], None]

FIRST = "first"
SECOND = "second"
UNSET = "unset"
RESULT = 42
EXIT_STATUS = 3
TASK_ROLE = "kwik-test-task-role"
SEEDED_ROLE = "kwik-test-seeded-role"
CANCELLED = "cancelled"
RESUMED = "resumed"
INTERRUPTED = "interrupted"
CLEANED = "cleaned up"
CALLBACK_ERROR = "callback failure for the test"
TASK_ERROR = "background task failure for the test"
# Part of the message `run` logs when it stops waiting for the clean-up.
CUT_SHORT = "was cut short"
# What `run` says to do where it refuses to work: only awaiting the function would fail in its `transaction()`.
INSTEAD_OF_RUN = r"await the coroutine function.*transaction\(\).*session as a parameter.*task_runner"
SETTINGS_ERROR = "settings failure for the test"
# How often a signal that found the loop busy is sent again.
SIGNAL_INTERVAL = 0.01
SHORT_CLEANUP = 0.05
SETTABLE_SIGNALS = (signal.SIGALRM, signal.SIGUSR1, signal.SIGUSR2, signal.SIGTERM, signal.SIGHUP)
# Widens the race between two threads that need the settings at the same time.
SETTINGS_DELAY = 0.05
# The instructions between which Python runs signal handlers, and a tool of `sys.monitoring` that no other tool uses.
SIGNAL_POINTS = frozenset({"RESUME", "JUMP_BACKWARD", "CALL", "CALL_KW", "CALL_FUNCTION_EX"})
MONITORING_TOOL = 4
# Limit on waits that end much sooner unless something is broken.
WAIT_LIMIT = 30.0
SLOW_STATEMENT = f"SELECT pg_sleep({WAIT_LIMIT})"
# Ends long before the statement would by itself.
END_LIMIT = WAIT_LIMIT / 3
RUNNING = text(
    "SELECT count(*) FROM pg_stat_activity "
    "WHERE datname = current_database() AND state = 'active' AND query = :statement"
)
SHORT_CHECK = 0.1
CHECK_INTERVAL = text("SELECT current_setting('client_connection_check_interval')")
KWIK_INTERVAL = "10s"
OWN_INTERVAL = "7s"
REFUSED_INTERVAL = -1.0
NO_CHECK = "0"
UNKNOWN_PARAMETER = "client_connection_check_of_a_newer_server"
# In the place of the parameter it makes the statement a syntax error.
NO_SQL = "'"
# Part of the message about a server that cannot do the check.
REFUSED = "refuses client_connection_check_interval"

request_id: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default=UNSET)


class TimeLimitError(Exception):
    """What the signal handler of a task queue raises when a task has run for too long."""


def exceed_limit(_signum: int, _frame: FrameType | None) -> NoReturn:
    """Raise `TimeLimitError` in whatever code the signal interrupts."""
    raise TimeLimitError


def exceed_limit_while_waiting(_signum: int, frame: FrameType | None) -> None:
    """Raise `TimeLimitError` when the signal interrupts the loop waiting for I/O; send the signal again otherwise."""
    if frame is not None and frame.f_globals["__name__"] == "selectors" and frame.f_code.co_name == "select":
        raise TimeLimitError
    send_alarm_soon()


def exit_process(_signum: int, _frame: FrameType | None) -> NoReturn:
    """Exit, as the handler of a signal that ends the process does."""
    sys.exit(EXIT_STATUS)


def ignore_signal(_signum: int, _frame: FrameType | None) -> None:
    """Do nothing."""


def press_ctrl_c_and_catch_it() -> None:
    """Send SIGINT to this thread and swallow the exception it raises."""
    with contextlib.suppress(KeyboardInterrupt):
        signal.raise_signal(signal.SIGINT)


def send_alarm_soon() -> None:
    """Send SIGALRM to this process in a moment."""
    signal.setitimer(signal.ITIMER_REAL, SIGNAL_INTERVAL)


def signal_before_the_loop_runs(monkeypatch: pytest.MonkeyPatch, signum: int) -> list[int]:
    """Send the signal once, after the next run wrapped the handlers and before its loop runs; return what is unsent."""
    copy_context = contextvars.copy_context
    signals = [signum]

    def signal_and_copy_context() -> contextvars.Context:
        if signals:
            signal.raise_signal(signals.pop())
        return copy_context()

    monkeypatch.setattr(contextvars, "copy_context", signal_and_copy_context)
    return signals


@pytest.fixture
def set_signal_handler() -> Generator[SetSignalHandler, None, None]:
    """
    Return a function that sets the handler of one of `SETTABLE_SIGNALS`; afterwards the previous ones are back.

    During the test SIGINT has Python's default handler, also when the test process was started with SIGINT ignored, as
    a background job of a shell is.
    """
    previous = {signum: signal.getsignal(signum) for signum in (*SETTABLE_SIGNALS, signal.SIGINT)}

    def install(signum: int, handler: SignalHandler) -> None:
        assert signum in SETTABLE_SIGNALS
        signal.signal(signum, handler)

    try:
        signal.signal(signal.SIGINT, signal.default_int_handler)
        yield install
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        for signum, handler in previous.items():
            signal.signal(signum, handler)


@pytest.fixture(params=["handler", "handler-while-waiting", "late-handler-in-callback", "late-handler-while-waiting"])
def interrupt(request: pytest.FixtureRequest, set_signal_handler: SetSignalHandler) -> Callable[[], None]:
    """
    Return a function that a coroutine calls just before it waits, to be interrupted by a time limit.

    The test runs once for each way there is. A handler set before `run` is wrapped by it, wherever the signal hits: in
    the coroutine's own code, or while the loop waits. A late handler, set by the coroutine, is not; it raises inside a
    callback, where asyncio catches the exception, or while the loop waits, from where the exception leaves the loop.
    """
    is_late = request.param.startswith("late")
    is_waiting = request.param.endswith("waiting")
    handler = exceed_limit_while_waiting if is_waiting else exceed_limit
    if not is_late:
        set_signal_handler(signal.SIGALRM, handler)

    def send() -> None:
        if is_late:
            set_signal_handler(signal.SIGALRM, handler)
        if is_waiting:
            send_alarm_soon()
        elif is_late:
            asyncio.get_running_loop().call_soon(signal.raise_signal, signal.SIGALRM)
        else:
            signal.raise_signal(signal.SIGALRM)

    return send


@pytest.fixture
def runner(settings: BaseKwikSettings) -> AsyncRunner:
    """Return a runner for the test database."""
    return AsyncRunner(lambda: settings)


@pytest.fixture
def role_name(runner: AsyncRunner, admin_user: User) -> Generator[str, None, None]:  # noqa: ARG001 - the tables
    """Return the name for a role a test commits for real, and delete that role afterwards."""
    name = marker_name()

    async def delete_role() -> None:
        async with runner.transaction() as session:
            await session.execute(delete(Role).where(Role.name == name))

    try:
        yield name
    finally:
        runner.run(delete_role)


@pytest.fixture
def created_engines() -> Generator[list[Engine | AsyncEngine], None, None]:
    """Collect the engines kwik creates during the test."""
    engines: list[Engine | AsyncEngine] = []
    unregister = on_engine_created(engines.append)
    try:
        yield engines
    finally:
        unregister()


@pytest.fixture
async def seeded_role(role_factory: RoleFactory) -> Role:
    """Return a role flushed in the test's session and committed nowhere."""
    return await role_factory(name=SEEDED_ROLE)


@pytest.fixture
def settings_without_set_config(settings: BaseKwikSettings) -> Generator[BaseKwikSettings, None, None]:
    """Return the settings of a role that may not call `set_config`, as on some servers, in a database of its own."""
    name = f"kwik_test_denied_{uuid4().hex}"
    url = make_url(settings.SQLALCHEMY_DATABASE_URI).set(database=name)

    def with_url(url: URL) -> BaseKwikSettings:
        return settings.model_copy(update={"SQLALCHEMY_DATABASE_URI": url.render_as_string(hide_password=False)})

    def execute(settings: BaseKwikSettings, *statements: str) -> None:
        engine = create_engine(settings)
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            for statement in statements:
                connection.execute(text(statement))
        engine.dispose()

    execute(settings, f"CREATE ROLE {name} LOGIN PASSWORD '{name}'", f"CREATE DATABASE {name}")
    try:
        execute(with_url(url), "REVOKE EXECUTE ON FUNCTION set_config(text, text, boolean) FROM PUBLIC")
        yield with_url(url.set(username=name, password=name))
    finally:
        execute(settings, f"DROP DATABASE {name} WITH (FORCE)", f"DROP ROLE {name}")


def wait_for_child(child: int) -> int | None:
    """Return the exit status of the process `child`, or kill it and return None when it does not end in time."""
    deadline = time.monotonic() + WAIT_LIMIT
    while time.monotonic() < deadline:
        ended, status = os.waitpid(child, os.WNOHANG)
        if ended:
            return os.waitstatus_to_exitcode(status)
        time.sleep(SIGNAL_INTERVAL)
    os.kill(child, signal.SIGKILL)
    os.waitpid(child, 0)
    return None


def refuse_settings() -> NoReturn:
    """Stand in for the settings factory of a runner that must not need its settings."""
    pytest.fail("the settings factory was called")


async def count_roles(runner: AsyncRunner, name: str) -> int:
    """Return how many roles named `name` a transaction of `runner` sees."""
    async with runner.transaction(commit=False) as session:
        return await session.scalar(select(func.count()).select_from(Role).where(Role.name == name)) or 0


async def check_interval(runner: AsyncRunner) -> str:
    """Return how often the server looks for the client of a transaction of `runner`."""
    async with runner.transaction() as session:
        return await session.scalar(CHECK_INTERVAL)


def listen_to_connections(listener: Callable[[DBAPIConnection, object], None]) -> Callable[[], None]:
    """Call `listener` with each connection of the engines kwik creates, as an application can; return the way back."""
    return on_engine_created(lambda engine: event.listen(engine.sync_engine, "connect", listener))


async def add_role(runner: AsyncRunner, name: str, admin_user: User, *, commit: bool = True) -> None:
    """Add a role named `name` in a transaction of `runner`."""
    async with runner.transaction(commit=commit) as session:
        session.add(Role(name=name, is_active=True, creator_user_id=admin_user.id))


# What `run` returns, and the transactions of the coroutine it runs.


def test_run_returns_the_result_and_commits(runner: AsyncRunner, role_name: str, admin_user: User) -> None:
    """`run` passes its arguments on and returns the result; the transaction commits and runs its callbacks."""
    committed: list[str] = []

    async def body(name: str, *, result: int) -> int:
        async with runner.transaction() as session:
            assert isinstance(session, KwikAsyncSession)
            session.add(Role(name=name, is_active=True, creator_user_id=admin_user.id))
            after_commit(session, committed.append, name)
            assert committed == []
        return result

    assert runner.run(body, role_name, result=RESULT) == RESULT

    assert committed == [role_name]
    assert runner.run(count_roles, runner, role_name) == 1


def test_transaction_without_commit_discards(runner: AsyncRunner, role_name: str, admin_user: User) -> None:
    """With `commit=False` the work of the block is rolled back."""
    runner.run(add_role, runner, role_name, admin_user, commit=False)

    assert runner.run(count_roles, runner, role_name) == 0


def test_an_error_rolls_back_and_leaves_run(runner: AsyncRunner, role_name: str, admin_user: User) -> None:
    """An exception of the coroutine rolls its transaction back and is raised by `run`."""

    async def body() -> None:
        async with runner.transaction() as session:
            session.add(Role(name=role_name, is_active=True, creator_user_id=admin_user.id))
            await session.flush()
            raise ValueError(TASK_ERROR)

    with pytest.raises(ValueError, match=TASK_ERROR):
        runner.run(body)

    assert runner.run(count_roles, runner, role_name) == 0


async def test_transaction_outside_run_is_refused() -> None:
    """A coroutine that `run` does not drive gets no transaction, and the error names each way to get a session."""
    runner = AsyncRunner(refuse_settings)

    with pytest.raises(RuntimeError, match=r"run\(\).*session as a parameter.*task_runner"):
        async with runner.transaction():
            pytest.fail("the block ran")


# Where `run` refuses to work.


async def test_run_is_refused_where_a_loop_runs() -> None:
    """Inside a running loop `run` raises with what to do instead, and does not call the coroutine function."""
    calls: list[str] = []

    async def body() -> None:
        calls.append(FIRST)

    def call(name: str) -> Any:  # noqa: ANN401 - whatever the coroutine function gives
        calls.append(name)
        return body()

    with pytest.raises(RuntimeError, match=rf"event loop is running.*{INSTEAD_OF_RUN}"):
        AsyncRunner(refuse_settings).run(call, SECOND)

    assert calls == []


@pytest.mark.parametrize("is_cancelled", [False, True])
async def test_run_is_refused_in_an_anyio_worker_thread(is_cancelled: bool) -> None:  # noqa: FBT001
    """In a worker thread of the application's loop `run` raises too, also when the caller was cancelled meanwhile."""
    calls: list[str] = []
    errors: list[str] = []

    async def body() -> None:
        calls.append(FIRST)

    def sync_handler() -> None:
        if is_cancelled:
            anyio.from_thread.run_sync(scope.cancel)
        try:
            AsyncRunner(refuse_settings).run(body)
        except RuntimeError as error:
            errors.append(str(error))

    with anyio.CancelScope() as scope:
        await run_blocking(sync_handler)

    assert calls == []
    assert len(errors) == 1
    assert re.search(rf"AnyIO worker thread.*{INSTEAD_OF_RUN}", errors[0])


# Contexts, settings and engines.


def test_context_variables_do_not_leak() -> None:
    """The coroutine sees the caller's context variables; what it sets reaches neither the caller nor the next run."""
    runner = AsyncRunner(refuse_settings)

    async def body() -> str:
        seen = request_id.get()
        request_id.set(RESUMED)
        return seen

    def call_twice() -> list[str]:
        request_id.set(FIRST)
        seen = [runner.run(body), request_id.get()]
        request_id.set(SECOND)
        return [*seen, runner.run(body), request_id.get()]

    assert contextvars.copy_context().run(call_twice) == [FIRST, FIRST, SECOND, SECOND]


def test_settings_factory_is_called_once_on_first_use(settings: BaseKwikSettings) -> None:
    """Neither the constructor nor a run without a transaction calls the factory; later runs reuse its value."""
    calls: list[str] = []

    def make_settings() -> BaseKwikSettings:
        calls.append(FIRST)
        return settings

    async def without_transaction() -> int:
        return RESULT

    async def with_transaction() -> None:
        async with runner.transaction() as session:
            await session.execute(select(1))

    runner = AsyncRunner(make_settings)
    assert runner.run(without_transaction) == RESULT
    assert calls == []

    runner.run(with_transaction)
    runner.run(with_transaction)
    assert calls == [FIRST]


def test_settings_in_the_place_of_the_factory_are_refused(settings: BaseKwikSettings) -> None:
    """An instance of the settings is refused when the runner is made, not at its first transaction."""
    with pytest.raises(
        TypeError, match=rf"^AsyncRunner needs a callable .*, not an instance of .*{type(settings).__name__}"
    ):
        AsyncRunner(settings)  # type: ignore[arg-type]


def test_a_failing_settings_factory_is_called_again(settings: BaseKwikSettings) -> None:
    """An exception of the factory is raised, and the next use tries again."""
    calls: list[str] = []

    def make_settings() -> BaseKwikSettings:
        calls.append(FIRST)
        if len(calls) == 1:
            raise ValueError(SETTINGS_ERROR)
        return settings

    async def body() -> int | None:
        async with runner.transaction() as session:
            return await session.scalar(select(RESULT))

    runner = AsyncRunner(make_settings)
    with pytest.raises(ValueError, match=SETTINGS_ERROR):
        runner.run(body)

    assert runner.run(body) == RESULT


def test_each_run_has_one_engine(runner: AsyncRunner, created_engines: list[Engine | AsyncEngine]) -> None:
    """All transactions of a run share an engine without a pool, created once and disposed when the run ends."""
    disposed: list[Engine] = []

    async def body() -> None:
        async with runner.transaction() as session:
            await session.execute(select(1))
        engine = created_engines[-1].sync_engine
        event.listen(engine, "engine_disposed", disposed.append)
        async with runner.transaction() as first, runner.transaction() as second:
            assert first.bind is second.bind is created_engines[-1]
        assert isinstance(engine.pool, NullPool)
        assert engine not in disposed

    runner.run(body)
    runner.run(body)

    assert len(created_engines) == len({id(engine) for engine in created_engines}) == len([FIRST, SECOND])
    assert disposed == [engine.sync_engine for engine in created_engines]


def test_two_threads_run_at_the_same_time(
    settings: BaseKwikSettings, created_engines: list[Engine | AsyncEngine]
) -> None:
    """Two overlapping runs of one runner have an engine each, and call the settings factory once between them."""
    calls: list[str] = []
    names = [FIRST, SECOND]
    barrier = threading.Barrier(len(names), timeout=WAIT_LIMIT)

    def make_settings() -> BaseKwikSettings:
        calls.append(FIRST)
        time.sleep(SETTINGS_DELAY)
        return settings

    async def body(name: str) -> tuple[str | None, object]:
        barrier.wait()
        async with runner.transaction() as session:
            seen = await session.scalar(select(text(f"'{name}'")))
            barrier.wait()
        return seen, session.bind

    runner = AsyncRunner(make_settings)
    with ThreadPoolExecutor(len(names)) as threads:
        results = list(threads.map(lambda name: runner.run(body, name), names))

    assert [seen for seen, _ in results] == names
    assert {id(bind) for _, bind in results} == {id(engine) for engine in created_engines}
    assert len(created_engines) == len(names)
    assert calls == [FIRST]


# Interruptions.


def test_an_interruption_cancels_and_rolls_back(
    runner: AsyncRunner, role_name: str, admin_user: User, interrupt: Callable[[], None]
) -> None:
    """However the time limit reaches `run`, the coroutine is cancelled and rolls back, and `run` raises the limit."""
    steps: list[str] = []

    async def body() -> None:
        async with runner.transaction() as session:
            session.add(Role(name=role_name, is_active=True, creator_user_id=admin_user.id))
            await session.flush()
            interrupt()
            steps.append(INTERRUPTED)
            try:
                await session.execute(text(SLOW_STATEMENT))
            except asyncio.CancelledError:
                steps.append(CANCELLED)
                raise
            steps.append(RESUMED)

    async def clean_up() -> None:
        async with runner.transaction() as session:
            await end_statement(session, SLOW_STATEMENT)

    try:
        with pytest.raises(TimeLimitError):
            runner.run(body)

        assert steps == [INTERRUPTED, CANCELLED]
        # The server may still run the statement: the count sees what is committed, and waits for no lock.
        assert runner.run(count_roles, runner, role_name) == 0
        assert steps == [INTERRUPTED, CANCELLED]
    finally:
        runner.run(clean_up)


def test_the_server_ends_the_statement_of_an_interrupted_run(
    runner: AsyncRunner, set_signal_handler: SetSignalHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the request to cancel has no effect, the server ends the statement soon after the connection is closed."""
    monkeypatch.setattr(kwik.runner, "CLIENT_CHECK_INTERVAL", SHORT_CHECK)
    set_signal_handler(signal.SIGALRM, exceed_limit_while_waiting)
    requests: list[psycopg.AsyncConnection] = []

    async def request_nothing(connection: psycopg.AsyncConnection, **_timeout: float) -> None:
        requests.append(connection)

    async def body() -> None:
        async with runner.transaction() as session:
            await session.execute(select(1))
            send_alarm_soon()
            await session.execute(text(SLOW_STATEMENT))

    async def statement_ends() -> bool:
        deadline = time.monotonic() + END_LIMIT
        while time.monotonic() < deadline:
            # A transaction of its own each time: the view is a snapshot taken once per transaction.
            async with runner.transaction() as session:
                if not await session.scalar(RUNNING, {"statement": SLOW_STATEMENT}):
                    return True
            await asyncio.sleep(SIGNAL_INTERVAL)
        return False

    async def clean_up() -> None:
        async with runner.transaction() as session:
            await end_statement(session, SLOW_STATEMENT)

    monkeypatch.setattr(psycopg.AsyncConnection, "cancel_safe", request_nothing)
    try:
        with pytest.raises(TimeLimitError):
            runner.run(body)

        # psycopg asks only while the server works on a statement.
        assert requests
        assert runner.run(statement_ends)
    finally:
        runner.run(clean_up)


def test_the_connections_of_a_run_come_as_they_were(runner: AsyncRunner) -> None:
    """The server looks for the client every ten seconds; no transaction is open, and autocommit is still off."""
    states: list[tuple[TransactionStatus, bool]] = []

    def note(connection: DBAPIConnection, _record: object) -> None:
        states.append((connection.driver_connection.info.transaction_status, connection.autocommit))

    unregister = listen_to_connections(note)
    try:
        assert runner.run(check_interval, runner) == KWIK_INTERVAL
    finally:
        unregister()

    assert states == [(TransactionStatus.IDLE, False)]


def test_a_rollback_keeps_the_check(runner: AsyncRunner) -> None:
    """The setting belongs to the connection, not to its first transaction."""

    async def body() -> str:
        async with runner.transaction() as session:
            await session.execute(select(1))
            await session.rollback()
            return await session.scalar(CHECK_INTERVAL)

    assert runner.run(body) == KWIK_INTERVAL


def test_an_interval_of_the_database_stays(runner: AsyncRunner, settings: BaseKwikSettings) -> None:
    """A role, a database or the server may have a value of its own, which kwik does not replace."""
    # Not for the role everywhere: the other workers have it too.
    role = f'ALTER ROLE CURRENT_USER IN DATABASE "{settings.POSTGRES_DB}"'

    async def execute(statement: str) -> None:
        async with runner.transaction() as session:
            await session.execute(text(statement))

    runner.run(execute, f"{role} SET client_connection_check_interval = '{OWN_INTERVAL}'")
    try:
        assert runner.run(check_interval, runner) == OWN_INTERVAL
    finally:
        runner.run(execute, f"{role} RESET client_connection_check_interval")


def test_a_listener_of_the_application_can_turn_the_check_off(runner: AsyncRunner) -> None:
    """The listener that an application puts on the engine comes after kwik's, so also a 0 that it sets stays."""

    def turn_off(connection: DBAPIConnection, _record: object) -> None:
        cursor = connection.cursor()
        cursor.execute("SET client_connection_check_interval = 0")
        cursor.close()
        connection.commit()

    unregister = listen_to_connections(turn_off)
    try:
        assert runner.run(check_interval, runner) == NO_CHECK
    finally:
        unregister()


@pytest.mark.parametrize("target", [Engine, Pool])
def test_a_connection_in_a_transaction_gets_no_check(runner: AsyncRunner, target: type) -> None:
    """A listener on a class of SQLAlchemy comes before kwik's, and may leave a transaction open; the run works."""

    def begin(connection: DBAPIConnection, _record: object) -> None:
        cursor = connection.cursor()
        cursor.execute("SELECT 1")
        cursor.close()

    event.listen(target, "connect", begin)
    try:
        assert runner.run(check_interval, runner) == NO_CHECK
    finally:
        event.remove(target, "connect", begin)


def test_a_server_that_does_not_know_the_check(runner: AsyncRunner, monkeypatch: pytest.MonkeyPatch) -> None:
    """A server before PostgreSQL 14 has no such parameter: the run works, and nothing is set."""
    monkeypatch.setattr(kwik.runner, "_CLIENT_CHECK", UNKNOWN_PARAMETER)

    assert runner.run(check_interval, runner) == NO_CHECK


def test_a_server_that_refuses_the_check_is_asked_once(
    runner: AsyncRunner, monkeypatch: pytest.MonkeyPatch, loguru_messages: list[str]
) -> None:
    """A run works on a system without the check, and the later connections do not ask, which the server would log."""
    monkeypatch.setattr(kwik.runner, "CLIENT_CHECK_INTERVAL", REFUSED_INTERVAL)

    assert runner.run(check_interval, runner) == NO_CHECK

    monkeypatch.setattr(kwik.runner, "CLIENT_CHECK_INTERVAL", SHORT_CHECK)
    assert runner.run(check_interval, runner) == NO_CHECK
    [message] = loguru_messages
    assert REFUSED in message


def test_a_role_that_may_not_ask_for_the_check_asks_once(
    settings_without_set_config: BaseKwikSettings, loguru_messages: list[str]
) -> None:
    """The denial stays, so it counts as a refusal of the server: the runs work, and one message says it."""
    runner = AsyncRunner(lambda: settings_without_set_config)

    assert runner.run(check_interval, runner) == NO_CHECK
    assert runner.run(check_interval, runner) == NO_CHECK

    [message] = loguru_messages
    assert REFUSED in message


def test_another_error_of_the_check_counts_for_one_connection(
    runner: AsyncRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run goes on with the connection as it was, and the next connection asks again."""
    states: list[tuple[TransactionStatus, bool]] = []

    def note(connection: DBAPIConnection, _record: object) -> None:
        states.append((connection.driver_connection.info.transaction_status, connection.autocommit))

    unregister = listen_to_connections(note)
    try:
        with monkeypatch.context() as patched:
            patched.setattr(kwik.runner, "_CLIENT_CHECK", NO_SQL)
            assert runner.run(check_interval, runner) == NO_CHECK
        assert runner.run(check_interval, runner) == KWIK_INTERVAL
    finally:
        unregister()

    assert states == [(TransactionStatus.IDLE, False)] * len([FIRST, SECOND])


@pytest.mark.usefixtures("set_signal_handler")
def test_ctrl_c_interrupts_like_a_time_limit() -> None:
    """The first Ctrl-C cancels the coroutine, which can clean up, and `run` raises `KeyboardInterrupt`."""
    steps: list[str] = []

    async def body() -> None:
        signal.raise_signal(signal.SIGINT)
        try:
            await asyncio.sleep(WAIT_LIMIT)
        finally:
            await asyncio.sleep(0)
            steps.append(CLEANED)

    with pytest.raises(KeyboardInterrupt):
        AsyncRunner(refuse_settings).run(body)

    assert steps == [CLEANED]


@pytest.mark.usefixtures("set_signal_handler")
def test_a_second_ctrl_c_does_not_wait_for_the_clean_up() -> None:
    """Ctrl-C raises at once while the coroutine cleans up, and is not reported as an exception that `run` drops."""
    steps: list[str] = []
    reports: list[dict[str, Any]] = []

    async def body() -> None:
        asyncio.get_running_loop().default_exception_handler = reports.append  # type: ignore[assignment, method-assign]
        signal.raise_signal(signal.SIGINT)
        try:
            await asyncio.sleep(WAIT_LIMIT)
        finally:
            await asyncio.sleep(0)
            signal.raise_signal(signal.SIGINT)
            steps.append(CLEANED)

    with pytest.raises(KeyboardInterrupt):
        AsyncRunner(refuse_settings).run(body)

    assert steps == []
    assert reports == []


def test_a_handler_that_does_not_raise_works_as_before(set_signal_handler: SetSignalHandler) -> None:
    """A signal handler that returns is called with the signal and the frame, and interrupts nothing."""
    received: list[tuple[int, bool]] = []
    set_signal_handler(signal.SIGALRM, lambda signum, frame: received.append((signum, frame is not None)))

    async def body() -> int:
        signal.raise_signal(signal.SIGALRM)
        await asyncio.sleep(0)
        return RESULT

    assert AsyncRunner(refuse_settings).run(body) == RESULT
    assert received == [(signal.SIGALRM, True)]


def test_a_signal_before_the_coroutine_starts(
    set_signal_handler: SetSignalHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the time limit comes while `run` still prepares the loop, the coroutine function is not called."""
    set_signal_handler(signal.SIGALRM, exceed_limit)
    signals = signal_before_the_loop_runs(monkeypatch, signal.SIGALRM)
    calls: list[str] = []

    async def body() -> None:
        calls.append(FIRST)

    with pytest.raises(TimeLimitError):
        AsyncRunner(refuse_settings).run(body)

    assert signals == []
    assert calls == []


@pytest.mark.parametrize("is_restored_late", [False, True])
def test_a_wrapper_that_outlives_the_run_lets_the_exception_through(
    set_signal_handler: SetSignalHandler,
    is_restored_late: bool,  # noqa: FBT001
) -> None:
    """
    A handler works again after a run during which other code took it from `signal.getsignal`.

    The code either puts it back after the run, or sets a handler of its own that calls it.
    """
    set_signal_handler(signal.SIGUSR1, exit_process)
    kept: list[Any] = []

    def call_the_kept_one(signum: int, frame: FrameType | None) -> None:
        kept[0](signum, frame)

    async def body() -> None:
        kept.append(signal.getsignal(signal.SIGUSR1))
        set_signal_handler(signal.SIGUSR1, call_the_kept_one)

    async def wait_for_the_exit() -> None:
        signal.raise_signal(signal.SIGUSR1)
        await asyncio.sleep(WAIT_LIMIT)

    runner = AsyncRunner(refuse_settings)
    runner.run(body)
    if is_restored_late:
        set_signal_handler(signal.SIGUSR1, kept[0])

    with pytest.raises(SystemExit):
        signal.raise_signal(signal.SIGUSR1)
    with pytest.raises(SystemExit):
        runner.run(wait_for_the_exit)
    if is_restored_late:
        # The next run does not wrap the wrapper again, which would add a call for each run.
        assert signal.getsignal(signal.SIGUSR1) is exit_process


def test_a_signal_as_soon_as_the_handlers_are_back_ends_the_run(
    set_signal_handler: SetSignalHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A handler that raises just when all of them are back does not keep a wrapper that outlives the run at work."""
    set_signal_handler(signal.SIGALRM, exceed_limit)
    set_signal_handler(signal.SIGUSR1, exit_process)
    put_back = kwik.runner._Run._put_back
    kept: list[Any] = []

    def put_back_and_signal(run: Any, wrappers: Any) -> None:  # noqa: ANN401 - as `_Run._put_back`
        put_back(run, wrappers)
        signal.raise_signal(signal.SIGALRM)

    monkeypatch.setattr(kwik.runner._Run, "_put_back", put_back_and_signal)

    async def body() -> None:
        kept.append(signal.getsignal(signal.SIGUSR1))

    with pytest.raises(TimeLimitError):
        AsyncRunner(refuse_settings).run(body)

    with pytest.raises(SystemExit):
        kept[0](signal.SIGUSR1, None)


def test_a_run_in_a_signal_handler_leaves_the_outer_one_as_it_was(
    runner: AsyncRunner, set_signal_handler: SetSignalHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a signal handler has called `run` itself, the run it came in has its transactions and its wrappers."""
    steps: list[str] = []

    async def inner() -> None:
        steps.append(FIRST)

    async def outer() -> None:
        async with runner.transaction(commit=False):
            steps.append(SECOND)
        signal.raise_signal(signal.SIGUSR1)
        steps.append(INTERRUPTED)
        try:
            await asyncio.sleep(WAIT_LIMIT)
        finally:
            await asyncio.sleep(0)
            steps.append(CLEANED)

    def run_inner(_signum: int, _frame: FrameType | None) -> None:
        runner.run(inner)

    set_signal_handler(signal.SIGALRM, run_inner)
    set_signal_handler(signal.SIGUSR1, exit_process)
    signal_before_the_loop_runs(monkeypatch, signal.SIGALRM)

    with pytest.raises(SystemExit):
        runner.run(outer)

    assert steps == [FIRST, SECOND, INTERRUPTED, CLEANED]
    assert signal.getsignal(signal.SIGALRM) is run_inner
    assert signal.getsignal(signal.SIGUSR1) is exit_process


def test_a_time_limit_interrupts_a_run_in_a_signal_handler(
    set_signal_handler: SetSignalHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A signal during a run that a signal handler called interrupts that run, and then the one the handler came in."""
    runner = AsyncRunner(refuse_settings)
    steps: list[str] = []

    async def inner() -> None:
        signal.raise_signal(signal.SIGUSR1)
        try:
            await asyncio.sleep(WAIT_LIMIT)
        except asyncio.CancelledError:
            steps.append(CANCELLED)
            raise
        steps.append(RESUMED)

    async def outer() -> None:
        steps.append(SECOND)

    set_signal_handler(signal.SIGALRM, lambda _signum, _frame: runner.run(inner))
    set_signal_handler(signal.SIGUSR1, exceed_limit)
    signal_before_the_loop_runs(monkeypatch, signal.SIGALRM)

    with pytest.raises(TimeLimitError):
        runner.run(outer)

    assert steps == [CANCELLED]


# Other threads of the test process hold no lock that the child needs: it only sends itself a signal.
@pytest.mark.filterwarnings("ignore:.*use of fork:DeprecationWarning")
def test_a_child_process_of_the_coroutine_has_the_handlers_of_the_caller(set_signal_handler: SetSignalHandler) -> None:
    """In a process forked inside the coroutine, a handler that exits does exit."""
    set_signal_handler(signal.SIGUSR1, exit_process)

    async def body() -> int:
        child = os.fork()
        if child == 0:
            status: Any = None
            try:
                signal.raise_signal(signal.SIGUSR1)
            except SystemExit as error:
                status = error.code
            finally:
                # The child must not go on with the test.
                os._exit(EXIT_STATUS if status == EXIT_STATUS else 1)
        return child

    child = AsyncRunner(refuse_settings).run(body)

    assert wait_for_child(child) == EXIT_STATUS


@pytest.mark.parametrize("outcome", [None, ValueError(TASK_ERROR), TimeLimitError()])
def test_the_signal_handlers_are_put_back(set_signal_handler: SetSignalHandler, outcome: Exception | None) -> None:
    """After `run`, whether it returned, failed or was interrupted, the handlers are those the caller had."""
    set_signal_handler(signal.SIGALRM, exceed_limit)
    set_signal_handler(signal.SIGUSR1, exit_process)

    async def body() -> None:
        if isinstance(outcome, TimeLimitError):
            signal.raise_signal(signal.SIGALRM)
            await asyncio.sleep(WAIT_LIMIT)
        if outcome is not None:
            raise outcome

    with contextlib.suppress(ValueError, TimeLimitError):
        AsyncRunner(refuse_settings).run(body)

    assert signal.getsignal(signal.SIGALRM) is exceed_limit
    assert signal.getsignal(signal.SIGUSR1) is exit_process
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


def test_a_handler_the_coroutine_sets_stays(set_signal_handler: SetSignalHandler) -> None:
    """`run` puts a handler back only where its own is still installed."""
    set_signal_handler(signal.SIGALRM, exceed_limit)

    async def body() -> None:
        set_signal_handler(signal.SIGALRM, exit_process)

    AsyncRunner(refuse_settings).run(body)

    assert signal.getsignal(signal.SIGALRM) is exit_process


def test_a_signal_while_the_handlers_are_put_back(
    set_signal_handler: SetSignalHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A handler that raises as soon as it is back does not keep the others from coming back; `run` raises it."""
    signals = [signal.SIGALRM, signal.SIGUSR1]
    for signum in signals:
        set_signal_handler(signum, exceed_limit)
    set_handler = signal.signal
    sent: list[int] = []

    def set_handler_and_signal(signum: int, handler: Any) -> Any:  # noqa: ANN401 - as `signal.signal`
        previous = set_handler(signum, handler)
        if handler is exceed_limit and not sent:
            # The first of the two to come back, whichever it is.
            sent.append(signum)
            signal.raise_signal(signum)
        return previous

    monkeypatch.setattr(signal, "signal", set_handler_and_signal)

    async def body() -> None:
        """Return at once."""

    with pytest.raises(TimeLimitError):
        AsyncRunner(refuse_settings).run(body)

    assert len(sent) == 1
    assert [signal.getsignal(signum) for signum in signals] == [exceed_limit, exceed_limit]
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


@pytest.fixture
def signal_at_point() -> Generator[Callable[[int], list[str]], None, None]:
    """
    Return a function that sends SIGALRM when the next run reaches the given one of its points, counted from 1.

    The points are the instructions in the methods of the runner between which Python runs signal handlers. The
    function returns a list that has the point once it was reached.
    """
    members = [member for _, member in inspect.getmembers(kwik.runner._Run, inspect.isfunction)]
    codes = [inspect.unwrap(member).__code__ for member in (*members, AsyncRunner.run)]
    points = {
        (code, instruction.offset): f"{code.co_name}, line {instruction.positions.lineno}: {instruction.opname}"
        for code in codes
        for instruction in dis.get_instructions(code)
        if instruction.opname in SIGNAL_POINTS
    }
    waiting = 0
    reached: list[str] = []

    def on_instruction(code: CodeType, offset: int) -> None:
        nonlocal waiting
        if (code, offset) in points and waiting:
            waiting -= 1
            if not waiting:
                reached.append(points[code, offset])
                signal.raise_signal(signal.SIGALRM)

    def arm(point: int) -> list[str]:
        nonlocal waiting
        waiting = point
        reached.clear()
        return reached

    monitoring = sys.monitoring
    # A RESUME, at the start of a function and after each of its yields, has events of its own.
    events = (monitoring.events.INSTRUCTION, monitoring.events.PY_START, monitoring.events.PY_RESUME)
    monitoring.use_tool_id(MONITORING_TOOL, __name__)
    try:
        for each in events:
            monitoring.register_callback(MONITORING_TOOL, each, on_instruction)
        for code in codes:
            monitoring.set_local_events(MONITORING_TOOL, code, sum(events))
        yield arm
    finally:
        for code in codes:
            monitoring.set_local_events(MONITORING_TOOL, code, monitoring.events.NO_EVENTS)
        for each in events:
            monitoring.register_callback(MONITORING_TOOL, each, None)
        monitoring.free_tool_id(MONITORING_TOOL)


def test_a_signal_at_any_point_leaves_the_handlers_of_the_caller(
    set_signal_handler: SetSignalHandler,
    signal_at_point: Callable[[int], list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Wherever a time limit hits `run`, also while it wraps the handlers or puts them back, `run` raises it.

    Afterwards every handler is back. The five signals are in the order that `run` goes through: the one that raises
    comes after one without a handler, and before one whose handler the coroutine replaces.
    """
    signals = [signal.SIGUSR1, signal.SIGUSR2, signal.SIGALRM, signal.SIGTERM, signal.SIGHUP]
    monkeypatch.setattr(signal, "valid_signals", lambda: signals)
    runner = AsyncRunner(refuse_settings)
    visited: set[str] = set()
    not_back: dict[str, list[object]] = {}

    async def body() -> None:
        set_signal_handler(signal.SIGTERM, ignore_signal)

    for point in itertools.count(1):
        set_signal_handler(signal.SIGUSR2, signal.SIG_DFL)
        set_signal_handler(signal.SIGALRM, exceed_limit)
        for signum in (signal.SIGUSR1, signal.SIGTERM, signal.SIGHUP):
            set_signal_handler(signum, exit_process)
        reached = signal_at_point(point)
        with contextlib.suppress(TimeLimitError):
            runner.run(body)
            assert not reached, f"the time limit is lost at {reached}"
        if not reached:
            break
        visited.add(reached[0].rpartition(" ")[2])
        handlers = [signal.getsignal(signum) for signum in signals]
        if handlers not in (
            [exit_process, signal.SIG_DFL, exceed_limit, exit_process, exit_process],
            [exit_process, signal.SIG_DFL, exceed_limit, ignore_signal, exit_process],
        ):
            not_back[reached[0]] = handlers

    assert point > len(signals)
    assert "RESUME" in visited
    assert not_back == {}


@pytest.mark.parametrize(
    ("leave", "expected", "expected_steps"),
    [
        pytest.param(lambda: signal.raise_signal(signal.SIGUSR1), SystemExit, [CLEANED], id="handler"),
        pytest.param(lambda: sys.exit(EXIT_STATUS), SystemExit, [], id="clean-up"),
        # As with `asyncio.run`, Ctrl-C does not wait for a clean-up that has already begun.
        pytest.param(lambda: signal.raise_signal(signal.SIGINT), KeyboardInterrupt, [], id="ctrl-c"),
        pytest.param(press_ctrl_c_and_catch_it, KeyboardInterrupt, [CLEANED], id="ctrl-c-caught"),
    ],
)
def test_an_exit_during_the_clean_up_replaces_the_time_limit(
    set_signal_handler: SetSignalHandler,
    leave: Callable[[], None],
    expected: type[BaseException],
    expected_steps: list[str],
) -> None:
    """`SystemExit` and `KeyboardInterrupt` are never dropped for an ordinary exception that came first."""
    set_signal_handler(signal.SIGALRM, exceed_limit)
    set_signal_handler(signal.SIGUSR1, exit_process)
    steps: list[str] = []

    async def body() -> None:
        signal.raise_signal(signal.SIGALRM)
        try:
            await asyncio.sleep(WAIT_LIMIT)
        finally:
            leave()
            await asyncio.sleep(0)
            steps.append(CLEANED)

    with pytest.raises(expected) as raised:
        AsyncRunner(refuse_settings).run(body)

    assert getattr(raised.value, "code", EXIT_STATUS) == EXIT_STATUS
    assert steps == expected_steps


def test_a_second_time_limit_leaves_the_clean_up_alone(set_signal_handler: SetSignalHandler) -> None:
    """While the coroutine cleans up, what a signal handler raises is only logged; `run` raises the first exception."""
    failures = [ValueError(SECOND), ValueError(FIRST)]
    steps: list[str] = []
    reports: list[dict[str, Any]] = []

    def fail(_signum: int, _frame: FrameType | None) -> NoReturn:
        raise failures.pop()

    set_signal_handler(signal.SIGALRM, fail)

    async def body() -> None:
        asyncio.get_running_loop().default_exception_handler = reports.append  # type: ignore[assignment, method-assign]
        signal.raise_signal(signal.SIGALRM)
        try:
            await asyncio.sleep(WAIT_LIMIT)
        finally:
            signal.raise_signal(signal.SIGALRM)
            await asyncio.sleep(SIGNAL_INTERVAL)
            steps.append(CLEANED)

    with pytest.raises(ValueError, match=FIRST):
        AsyncRunner(refuse_settings).run(body)

    assert steps == [CLEANED]
    assert [str(report["exception"]) for report in reports] == [SECOND]


def test_a_second_failing_callback_leaves_the_clean_up_alone() -> None:
    """While the coroutine cleans up, what another callback raises is only logged; `run` raises the first exception."""
    steps: list[str] = []
    reports: list[dict[str, Any]] = []

    def fail(message: str) -> NoReturn:
        raise ValueError(message)

    async def body() -> None:
        loop = asyncio.get_running_loop()
        loop.default_exception_handler = reports.append  # type: ignore[assignment, method-assign]
        loop.call_soon(fail, FIRST)
        try:
            await asyncio.sleep(WAIT_LIMIT)
        finally:
            loop.call_soon(fail, SECOND)
            await asyncio.sleep(SIGNAL_INTERVAL)
            steps.append(CLEANED)

    with pytest.raises(ValueError, match=FIRST):
        AsyncRunner(refuse_settings).run(body)

    assert steps == [CLEANED]
    assert [str(report["exception"]) for report in reports] == [SECOND]


@pytest.mark.parametrize("in_callback", [False, True])
def test_an_interruption_at_the_end_lets_the_other_tasks_clean_up(
    set_signal_handler: SetSignalHandler,
    in_callback: bool,  # noqa: FBT001
) -> None:
    """After the coroutine has returned, an interruption is raised but does not cut off the tasks it left behind."""
    set_signal_handler(signal.SIGALRM, exceed_limit)
    steps: list[str] = []

    def fail() -> NoReturn:
        raise TimeLimitError

    async def left_behind() -> None:
        try:
            await asyncio.sleep(WAIT_LIMIT)
        finally:
            if in_callback:
                asyncio.get_running_loop().call_soon(fail)
            else:
                signal.raise_signal(signal.SIGALRM)
            await asyncio.sleep(SIGNAL_INTERVAL)
            steps.append(CLEANED)

    async def body() -> None:
        task = asyncio.create_task(left_behind())
        await asyncio.sleep(0)
        assert not task.done()

    with pytest.raises(TimeLimitError):
        AsyncRunner(refuse_settings).run(body)

    assert steps == [CLEANED]


def test_a_failure_of_the_callback_that_ends_the_loop_does_not_hang(
    monkeypatch: pytest.MonkeyPatch, loguru_messages: list[str]
) -> None:
    """When the exception hits the callback that stops the loop for a finished coroutine, `run` ends at once."""
    stop_loop = asyncio.base_events._run_until_complete_cb
    failures = [ValueError(CALLBACK_ERROR)]

    def fail_once(future: asyncio.Future[Any]) -> None:
        if failures:
            raise failures.pop()
        stop_loop(future)

    monkeypatch.setattr(asyncio.base_events, "_run_until_complete_cb", fail_once)

    async def body() -> int:
        return RESULT

    with pytest.raises(ValueError, match=CALLBACK_ERROR):
        AsyncRunner(refuse_settings).run(body)

    # It did not wait for the limit on the clean-up.
    assert loguru_messages == []


# The abandoned coroutine is destroyed when it is collected, which asyncio and SQLAlchemy report.
@pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")
@pytest.mark.filterwarnings("ignore:The garbage collector is trying to clean up non-checked-in connection")
def test_an_interrupted_coroutine_that_does_not_end_is_abandoned(  # noqa: PLR0913, PLR0917 - its fixtures
    runner: AsyncRunner,
    role_name: str,
    admin_user: User,
    interrupt: Callable[[], None],
    monkeypatch: pytest.MonkeyPatch,
    loguru_messages: list[str],
) -> None:
    """After the clean-up time `run` raises, though the coroutine still waits, and its connection is closed."""
    monkeypatch.setattr(kwik.runner, "CLEANUP_TIMEOUT", SHORT_CLEANUP)
    backends: list[int] = []
    reports: list[dict[str, Any]] = []

    async def body() -> None:
        asyncio.get_running_loop().default_exception_handler = reports.append  # type: ignore[assignment, method-assign]
        async with runner.transaction() as session:
            session.add(Role(name=role_name, is_active=True, creator_user_id=admin_user.id))
            await session.flush()
            backends.append(await session.scalar(text("SELECT pg_backend_pid()")))
            interrupt()
            deadline = time.monotonic() + WAIT_LIMIT
            while time.monotonic() < deadline:
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.sleep(WAIT_LIMIT)

    async def backend_is_gone(backend: int) -> bool:
        deadline = time.monotonic() + WAIT_LIMIT
        statement = text("SELECT count(*) FROM pg_stat_activity WHERE pid = :pid").bindparams(pid=backend)
        while time.monotonic() < deadline:
            # A transaction of its own each time: the view is a snapshot taken once per transaction.
            async with runner.transaction() as session:
                if await session.scalar(statement) == 0:
                    return True
            await asyncio.sleep(SIGNAL_INTERVAL)
        return False

    with pytest.raises(TimeLimitError):
        runner.run(body)

    assert any(CUT_SHORT in message for message in loguru_messages)
    # The error with which asyncio notes that the loop was stopped is not another interruption.
    assert reports == []
    assert runner.run(backend_is_gone, backends[0])
    assert runner.run(count_roles, runner, role_name) == 0
    gc.collect()


def test_the_limit_covers_the_threads_of_an_interrupted_coroutine(
    set_signal_handler: SetSignalHandler, monkeypatch: pytest.MonkeyPatch, loguru_messages: list[str]
) -> None:
    """After an interruption `run` does not wait longer than the limit for a thread of `asyncio.to_thread`."""
    monkeypatch.setattr(kwik.runner, "CLEANUP_TIMEOUT", SHORT_CLEANUP)
    set_signal_handler(signal.SIGALRM, exceed_limit)
    release = threading.Event()
    ended = threading.Event()

    def block() -> None:
        release.wait(WAIT_LIMIT)
        ended.set()

    async def body() -> None:
        signal.raise_signal(signal.SIGALRM)
        await asyncio.to_thread(block)

    try:
        with pytest.raises(TimeLimitError):
            AsyncRunner(refuse_settings).run(body)
        assert not ended.is_set()
        assert any(CUT_SHORT in message for message in loguru_messages)
    finally:
        release.set()
    assert ended.wait(WAIT_LIMIT)


def test_a_failed_background_task_cancels_nothing() -> None:
    """The error of a task nobody awaits goes to asyncio's default handler, and the coroutine goes on."""
    reports: list[dict[str, Any]] = []

    async def failing() -> None:
        raise ValueError(TASK_ERROR)

    async def body() -> int:
        loop = asyncio.get_running_loop()
        loop.default_exception_handler = reports.append  # type: ignore[assignment, method-assign]
        task = asyncio.create_task(failing())
        await asyncio.wait([task])
        del task
        gc.collect()
        await asyncio.sleep(0)
        return RESULT

    assert AsyncRunner(refuse_settings).run(body) == RESULT

    assert [str(report["exception"]) for report in reports] == [TASK_ERROR]


# Scripts.


@pytest.mark.parametrize("status", [None, 0, EXIT_STATUS])
def test_script_exits_with_the_status(status: int | None) -> None:
    """`script` runs the main function and exits with what it returned."""

    async def main() -> int | None:
        return status

    with pytest.raises(SystemExit) as exit_info:
        AsyncRunner(refuse_settings).script(main)

    assert exit_info.value.code == status


# The `task_runner` fixture.


@pytest.mark.usefixtures("task_runner")
async def test_task_runner_shows_the_test_data_to_an_awaited_task(
    session: KwikAsyncSession, seeded_role: Role, admin_user: User
) -> None:
    """Through `task_runner` a task body, whatever its runner, sees the test's data and the test sees its commit."""
    runner = AsyncRunner(refuse_settings)
    committed: list[str] = []

    async def body() -> int:
        async with runner.transaction() as task_session:
            assert isinstance(task_session, KwikAsyncSession)
            session_role = await task_session.scalar(select(Role).where(Role.name == seeded_role.name))
            assert session_role is not None
            task_session.add(Role(name=TASK_ROLE, is_active=True, creator_user_id=admin_user.id))
            after_commit(task_session, committed.append, TASK_ROLE)
        return session_role.id

    assert await body() == seeded_role.id

    assert committed == [TASK_ROLE]
    assert await session.scalar(select(func.count()).select_from(Role).where(Role.name == TASK_ROLE)) == 1


@pytest.mark.usefixtures("task_runner")
async def test_task_runner_keeps_the_commit_choice(session: KwikAsyncSession, admin_user: User) -> None:
    """Through `task_runner` a transaction with `commit=False` is still rolled back, and only that."""
    runner = AsyncRunner(refuse_settings)

    await add_role(runner, SEEDED_ROLE, admin_user)
    await add_role(runner, TASK_ROLE, admin_user, commit=False)

    assert await session.scalar(select(func.count()).select_from(Role).where(Role.name == SEEDED_ROLE)) == 1
    assert await count_roles(runner, TASK_ROLE) == 0


@pytest.mark.usefixtures("task_runner")
def test_task_runner_shows_the_test_data_to_a_task_run_by_a_sync_test(seeded_role: Role, admin_user: User) -> None:
    """A sync test can call the task itself: `run` works on the test's connection too."""
    runner = AsyncRunner(refuse_settings)

    assert runner.run(count_roles, runner, seeded_role.name) == 1
    runner.run(add_role, runner, TASK_ROLE, admin_user)
    assert runner.run(count_roles, runner, TASK_ROLE) == 1


@pytest.mark.usefixtures("task_runner")
def test_task_runner_refuses_a_thread_that_does_not_see_it(created_engines: list[Engine | AsyncEngine]) -> None:
    """A task started in a plain thread, which has no context of the test, is refused instead of committing for real."""
    runner = AsyncRunner(refuse_settings)

    with ThreadPoolExecutor(1) as threads:
        future = threads.submit(runner.run, count_roles, runner, TASK_ROLE)
        with pytest.raises(RuntimeError, match=r"task_runner.*thread"):
            future.result(WAIT_LIMIT)

    assert created_engines == []


async def test_task_runner_leaves_nothing_behind(session: KwikAsyncSession) -> None:
    """In a test without the fixture no transaction is overridden and nothing the tasks committed is left."""
    assert kwik.runner._transaction_override.get() is None
    assert not kwik.runner._is_overridden.is_set()
    assert await session.scalar(select(func.count()).select_from(Role).where(Role.name == TASK_ROLE)) == 0
