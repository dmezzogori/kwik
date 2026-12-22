"""
Tests for `AsyncRunner`, which runs async kwik code from task queues and scripts, and for the `task_runner` fixture.

The tests that call `run` are sync, as a task or a script is. Each test that commits for real writes one role, named by
the `role_name` fixture, which deletes it.

A time limit is a SIGALRM handler that raises, as the soft time limit of a task queue does. The tests choose where the
exception is raised instead of relying on a delay: a callback sends the signal to its own thread, and
`exceed_limit_while_waiting` raises only while the loop waits for I/O.
"""

from __future__ import annotations

import asyncio
import contextvars
import gc
import signal
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any, NoReturn

import anyio
import anyio.from_thread
import pytest
from sqlalchemy import delete, event, func, select, text
from sqlalchemy.pool import NullPool

import kwik.runner
from kwik.concurrency import run_blocking
from kwik.database import KwikAsyncSession, after_commit, on_engine_created
from kwik.models import Role
from kwik.runner import AsyncRunner
from tests.shared import marker_name

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from types import FrameType

    from sqlalchemy.engine import Engine
    from sqlalchemy.ext.asyncio import AsyncEngine

    from kwik._next.testing.fixtures.factories import RoleFactory
    from kwik.models import User
    from kwik.settings import BaseKwikSettings

type AlarmHandler = Callable[[int, FrameType | None], None]

FIRST = "first"
SECOND = "second"
UNSET = "unset"
RESULT = 42
EXIT_STATUS = 3
TASK_ROLE = "kwik-test-task-role"
SEEDED_ROLE = "kwik-test-seeded-role"
CANCELLED = "cancelled"
RESUMED = "resumed"
CALLBACK_ERROR = "callback failure for the test"
TASK_ERROR = "background task failure for the test"
SETTINGS_ERROR = "settings failure for the test"
# How often a signal that found the loop busy is sent again.
SIGNAL_INTERVAL = 0.01
SHORT_CLEANUP = 0.05
# Widens the race between two threads that need the settings at the same time.
SETTINGS_DELAY = 0.05
# Limits on waits that end much sooner unless something is broken.
THREAD_TIMEOUT = 30.0
BACKEND_TIMEOUT = 30.0

request_id: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default=UNSET)


class TimeLimitError(Exception):
    """What the signal handler of a task queue raises when a task has run for too long."""


def exceed_limit(_signum: int, _frame: FrameType | None) -> NoReturn:
    """Raise `TimeLimitError` in whatever code the signal interrupts."""
    raise TimeLimitError


def exceed_limit_while_waiting(_signum: int, frame: FrameType | None) -> None:
    """Raise `TimeLimitError` when the signal interrupts the loop waiting for I/O; send the signal again otherwise."""
    if frame is not None and frame.f_globals["__name__"] == "selectors":
        raise TimeLimitError
    send_alarm_soon()


def send_alarm_soon() -> None:
    """Send SIGALRM to this process in a moment."""
    signal.setitimer(signal.ITIMER_REAL, SIGNAL_INTERVAL)


@pytest.fixture
def set_alarm_handler() -> Generator[Callable[[AlarmHandler], None], None, None]:
    """Return a function that sets the SIGALRM handler; afterwards the timer stops and the previous handler is back."""
    previous = signal.getsignal(signal.SIGALRM)

    def install(handler: AlarmHandler) -> None:
        signal.signal(signal.SIGALRM, handler)

    try:
        yield install
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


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


def refuse_settings() -> NoReturn:
    """Stand in for the settings factory of a runner that must not need its settings."""
    pytest.fail("the settings factory was called")


async def count_roles(runner: AsyncRunner, name: str) -> int:
    """Return how many roles named `name` a transaction of `runner` sees."""
    async with runner.transaction(commit=False) as session:
        return await session.scalar(select(func.count()).select_from(Role).where(Role.name == name)) or 0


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
    """A coroutine that `run` does not drive gets no transaction, and the error names both ways to get one."""
    runner = AsyncRunner(refuse_settings)

    with pytest.raises(RuntimeError, match=r"run\(\).*task_runner"):
        async with runner.transaction():
            pytest.fail("the block ran")


# Where `run` refuses to work.


async def test_run_is_refused_where_a_loop_runs() -> None:
    """Inside a running loop `run` raises and does not call the coroutine function."""
    calls: list[str] = []

    async def body() -> None:
        calls.append(FIRST)

    def call(name: str) -> Any:  # noqa: ANN401 - whatever the coroutine function gives
        calls.append(name)
        return body()

    with pytest.raises(RuntimeError, match="event loop is running"):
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
    assert "AnyIO worker thread" in errors[0]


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
    barrier = threading.Barrier(len(names), timeout=THREAD_TIMEOUT)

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


def test_a_signal_while_awaiting_the_database_cancels_and_rolls_back(
    runner: AsyncRunner,
    role_name: str,
    admin_user: User,
    set_alarm_handler: Callable[[AlarmHandler], None],
) -> None:
    """An exception raised while the loop waits for the database cancels the coroutine, which rolls back."""
    set_alarm_handler(exceed_limit_while_waiting)
    steps: list[str] = []

    async def body() -> None:
        async with runner.transaction() as session:
            session.add(Role(name=role_name, is_active=True, creator_user_id=admin_user.id))
            await session.flush()
            send_alarm_soon()
            try:
                await session.execute(text("SELECT pg_sleep(60)"))
            except asyncio.CancelledError:
                steps.append(CANCELLED)
                raise
            steps.append(RESUMED)

    with pytest.raises(TimeLimitError):
        runner.run(body)

    assert steps == [CANCELLED]
    assert runner.run(count_roles, runner, role_name) == 0
    assert steps == [CANCELLED]


def test_a_signal_inside_a_loop_callback_is_raised(
    runner: AsyncRunner,
    role_name: str,
    admin_user: User,
    set_alarm_handler: Callable[[AlarmHandler], None],
) -> None:
    """An exception raised in a loop callback, which asyncio only logs, cancels the coroutine and leaves `run`."""
    set_alarm_handler(exceed_limit)
    steps: list[str] = []

    async def body() -> None:
        async with runner.transaction() as session:
            session.add(Role(name=role_name, is_active=True, creator_user_id=admin_user.id))
            await session.flush()
            asyncio.get_running_loop().call_soon(signal.raise_signal, signal.SIGALRM)
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                steps.append(CANCELLED)
                raise

    with pytest.raises(TimeLimitError):
        runner.run(body)

    assert steps == [CANCELLED]
    assert runner.run(count_roles, runner, role_name) == 0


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
            await asyncio.Event().wait()
        finally:
            failed = asyncio.Event()
            loop.call_soon(fail, SECOND)
            loop.call_soon(failed.set)
            await failed.wait()
            steps.append(CANCELLED)

    with pytest.raises(ValueError, match=FIRST):
        AsyncRunner(refuse_settings).run(body)

    assert steps == [CANCELLED]
    assert [str(report["exception"]) for report in reports] == [SECOND]


def test_a_failure_of_the_callback_that_ends_the_loop_does_not_hang(monkeypatch: pytest.MonkeyPatch) -> None:
    """When the exception hits the callback that stops the loop for a finished coroutine, `run` still ends."""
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


# The abandoned coroutine is destroyed when it is collected, which asyncio and SQLAlchemy report.
@pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")
@pytest.mark.filterwarnings("ignore:The garbage collector is trying to clean up non-checked-in connection")
@pytest.mark.parametrize("in_callback", [False, True])
def test_an_interrupted_coroutine_that_does_not_end_is_abandoned(  # noqa: PLR0913, PLR0917 - its fixtures
    runner: AsyncRunner,
    role_name: str,
    admin_user: User,
    set_alarm_handler: Callable[[AlarmHandler], None],
    monkeypatch: pytest.MonkeyPatch,
    loguru_messages: list[str],
    in_callback: bool,  # noqa: FBT001
) -> None:
    """After the clean-up time `run` raises, though the coroutine still waits, and its connection is closed."""
    monkeypatch.setattr(kwik.runner, "CLEANUP_TIMEOUT", SHORT_CLEANUP)
    set_alarm_handler(exceed_limit if in_callback else exceed_limit_while_waiting)
    backends: list[int] = []

    async def body() -> None:
        async with runner.transaction() as session:
            session.add(Role(name=role_name, is_active=True, creator_user_id=admin_user.id))
            await session.flush()
            backends.append(await session.scalar(text("SELECT pg_backend_pid()")))
            if in_callback:
                asyncio.get_running_loop().call_soon(signal.raise_signal, signal.SIGALRM)
            else:
                send_alarm_soon()
            while True:
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    continue

    async def backend_is_gone(backend: int) -> bool:
        deadline = time.monotonic() + BACKEND_TIMEOUT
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

    assert runner.run(backend_is_gone, backends[0])
    assert runner.run(count_roles, runner, role_name) == 0
    assert any("did not finish its clean-up" in message for message in loguru_messages)
    gc.collect()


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


async def test_task_runner_leaves_nothing_behind(session: KwikAsyncSession) -> None:
    """In a test without the fixture no transaction is overridden and nothing the tasks committed is left."""
    assert kwik.runner._transaction_override.get() is None
    assert await session.scalar(select(func.count()).select_from(Role).where(Role.name == TASK_ROLE)) == 0
