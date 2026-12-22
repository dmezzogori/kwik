"""
The application and client fixtures of the kwik testing plugin, and the sync and second sessions of a test.

- `kwik_app`: the application under test; override it with your own.
- `auth_store`: the auth session store of the default `kwik_app`, which alone requests it.
- `client`: a `KwikClient` for `kwik_app`, bound to the test's `session`.
- `kwik_allowed_thread_prefixes`: names of threads a test may leave running.
- `sync_engine`/`sync_session`: a sync engine on the test database, and a rolled-back session on it.
- `sibling_session`: a second async session on the test's connection.

An application's lifespan runs once per worker: `LifespanRegistry` starts it for the first test whose `client` or
`concurrent_client` uses the application, and stops it at the end of the test session, while the tables still exist. A
thread or task of the lifespan that still runs then is an error.
"""

from __future__ import annotations

import asyncio
import threading
from contextlib import aclosing, asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import anyio
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from kwik._next.api.api import api_router
from kwik._next.applications import Kwik
from kwik._next.auth import InMemoryAuthSessionStore
from kwik._next.testing.client import KwikClient
from kwik._next.testing.fixtures.transactions import bind_app_sessions, joined_session, rolled_back_sync_session
from kwik._next.testing.lifespan import LifespanTask
from kwik.database import create_engine
from kwik.testing._threads import DEFAULT_ALLOWED_THREAD_PREFIXES

if TYPE_CHECKING:
    import weakref
    from collections.abc import AsyncGenerator, Callable, Collection, Generator
    from contextlib import AbstractAsyncContextManager
    from types import TracebackType

    from fastapi import FastAPI
    from sqlalchemy.engine import Engine
    from sqlalchemy.ext.asyncio import AsyncEngine
    from sqlalchemy.orm import Session

    from kwik.database import KwikAsyncSession
    from kwik.models import User
    from kwik.settings import BaseKwikSettings

# How long a thread or task may still take to end after the test or the lifespan it belongs to, and how often that is
# checked, in seconds. Only what was left running is waited for.
_LEAK_GRACE = 0.2
_LEAK_POLL = 0.01


@dataclass(eq=False)
class _RunningLifespan:
    """The lifespan of an application, the threads its startup and shutdown started, and the prefixes it may leave."""

    task: LifespanTask
    threads: set[threading.Thread] = field(default_factory=set)
    allowed_thread_prefixes: set[str] = field(default_factory=set)

    def leftovers(self) -> tuple[list[threading.Thread], list[asyncio.Task[object]]]:
        """Return the threads and tasks of the lifespan that still run, but for the threads it may leave."""
        allowed = tuple(self.allowed_thread_prefixes)
        threads = [thread for thread in self.threads if thread.is_alive() and not thread.name.startswith(allowed)]
        return threads, [task for task in asyncio.all_tasks() if task.get_context().get(_lifespan) is self]


# The lifespan that a `LifespanRegistry` started and that this code is part of: set in the context of the lifespan's
# task, and so in that of every task the lifespan starts, at any time.
_lifespan: ContextVar[_RunningLifespan | None] = ContextVar("kwik_lifespan", default=None)


class _SessionsOfATest(async_sessionmaker[AsyncSession]):
    """
    The session factory of an application during a test, which gives the code of the lifespan sessions of its own.

    A task of the lifespan uses the database at moments that no test chooses. On the connection of the test its
    savepoints would get between those of a request, and its rollback would discard what the request committed.
    """

    def __init__(self, own: Callable[..., AsyncSession], of_the_test: async_sessionmaker[AsyncSession]) -> None:
        """Make the sessions of the lifespan with `own`, the factory the application had, and all others as given."""
        super().__init__(class_=of_the_test.class_, **of_the_test.kw)
        self._own = own

    def __call__(self, **local_kw: Any) -> AsyncSession:  # noqa: ANN401 - the arguments of the session
        """Return a session for the code that calls."""
        return self._own(**local_kw) if _lifespan.get() is not None else super().__call__(**local_kw)


class LifespanRegistry:
    """The running lifespan of every application the tests of a worker used, started on first use."""

    def __init__(self) -> None:
        """Create a registry without lifespans."""
        self._running: dict[FastAPI, _RunningLifespan] = {}
        self._ended: list[_RunningLifespan] = []

    @property
    def threads(self) -> set[threading.Thread]:
        """The threads that were started while a lifespan started."""
        return {thread for lifespan in (*self._running.values(), *self._ended) for thread in lifespan.threads}

    async def start(
        self, app: FastAPI, *, allowed_thread_prefixes: tuple[str, ...] = DEFAULT_ALLOWED_THREAD_PREFIXES
    ) -> None:
        """
        Run the startup of `app`, unless its lifespan runs already; one that failed is tried again.

        When the lifespan has crashed since its startup, the crash is raised, and the next call starts it anew. One
        that ended without an exception is started anew at once.
        Threads whose name starts with one of `allowed_thread_prefixes`, of this call or another one for `app`, may
        outlive the lifespan.
        """
        running = self._running.get(app)
        if running is not None and running.task.ended:
            self._ended.append(self._running.pop(app))
            await running.task.stop()
            running = None
        if running is None:
            running = _RunningLifespan(LifespanTask(app))
            token = _lifespan.set(running)
            try:
                with _started_threads(running.threads):
                    await running.task.start()
            except BaseException:
                self._ended.append(running)
                raise
            finally:
                _lifespan.reset(token)
            self._running[app] = running
        running.allowed_thread_prefixes.update(allowed_thread_prefixes)

    async def stop_all(self) -> None:
        """
        Run every shutdown, the last started first, and check that each lifespan left no thread or task running.

        Every lifespan is stopped, also when one fails. One failure is raised as it is, several in an `ExceptionGroup`.
        A task that is left is cancelled.
        """
        errors: list[Exception] = []
        while self._running:
            _, running = self._running.popitem()
            self._ended.append(running)
            try:
                with _started_threads(running.threads):
                    await running.task.stop()
            except Exception as error:  # noqa: BLE001 - every lifespan is stopped before the failures are raised
                errors.append(error)
        ended, self._ended = self._ended, []
        await _wait_until(lambda: not any(any(lifespan.leftovers()) for lifespan in ended))
        for lifespan in ended:
            problems = await _describe_leftovers("the lifespan of the application", *lifespan.leftovers())
            errors.extend(AssertionError(problem) for problem in problems)
        if len(errors) == 1:
            raise errors[0]
        if errors:
            msg = "stopping the lifespans of the applications failed"
            raise ExceptionGroup(msg, errors)


@contextmanager
def _started_threads(threads: set[threading.Thread]) -> Generator[None, None, None]:
    """Add the threads that are started while the block runs to `threads`."""
    before = set(threading.enumerate())
    try:
        yield
    finally:
        threads |= set(threading.enumerate()) - before


async def _wait_until(condition: Callable[[], bool]) -> None:
    """Return when `condition` holds, or after the grace period."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _LEAK_GRACE
    while not condition() and loop.time() < deadline:  # noqa: ASYNC110 - threads and tasks have no common event
        await asyncio.sleep(_LEAK_POLL)


async def _describe_leftovers(
    owner: str, threads: Collection[threading.Thread], tasks: Collection[asyncio.Task[object]]
) -> list[str]:
    """Describe the threads and tasks that `owner` left running, and cancel the tasks."""
    problems: list[str] = []
    if threads:
        names = sorted(thread.name for thread in threads)
        problems.append(f"{owner} started threads that are still running: {names}")
    if tasks:
        problems.append(f"{owner} started asyncio tasks that are still pending: {_task_names(tasks)}")
        for task in tasks:
            task.cancel()
        _, pending = await asyncio.wait(tasks, timeout=_LEAK_GRACE)
        if pending:
            problems.append(
                "tasks that go on after they were cancelled may now write to the worker's database: "
                f"{_task_names(pending)}"
            )
    return problems


class _LeakCheck:
    """
    The threads and asyncio tasks that were started after the check was created and still run.

    Threads whose name starts with an allowed prefix and what the lifespans of the registry started do not count.
    """

    def __init__(self, lifespans: LifespanRegistry, allowed_thread_prefixes: tuple[str, ...]) -> None:
        """Take note of what runs now."""
        self._lifespans = lifespans
        self._allowed_thread_prefixes = allowed_thread_prefixes
        self._threads = frozenset(threading.enumerate())
        self._tasks = frozenset(asyncio.all_tasks())

    async def problems(self) -> list[str]:
        """Describe what the test left running after a short grace period, and cancel its tasks."""
        await _wait_until(lambda: not (self._running_threads() or self._running_tasks()))
        return await _describe_leftovers("the test", self._running_threads(), self._running_tasks())

    def _running_threads(self) -> list[threading.Thread]:
        """Return the threads that count and are alive."""
        known = self._threads | self._lifespans.threads
        return [
            thread
            for thread in threading.enumerate()
            if thread not in known and not thread.name.startswith(self._allowed_thread_prefixes)
        ]

    def _running_tasks(self) -> list[asyncio.Task[object]]:
        """Return the tasks that count and are not done."""
        known = self._tasks | {asyncio.current_task()}
        return [task for task in asyncio.all_tasks() if task not in known and task.get_context().get(_lifespan) is None]


def _task_names(tasks: Collection[asyncio.Task[object]]) -> list[str]:
    """Return the name of each task with the qualified name of the coroutine it runs."""
    coroutines = [(task.get_name(), task.get_coro()) for task in tasks]
    return sorted(f"{name} ({getattr(coroutine, '__qualname__', repr(coroutine))})" for name, coroutine in coroutines)


@contextmanager
def _restored(app: FastAPI, problems: list[str]) -> Generator[None, None, None]:
    """
    Put back the state, the dependency overrides and the middleware stack of `app` when the block exits.

    An override the block left behind, or one of the application's that it removed, is added to `problems`.
    """
    if app.middleware_stack is None:
        app.middleware_stack = app.build_middleware_stack()
    middleware_stack = app.middleware_stack
    state = vars(app.state).setdefault("_state", {})
    state_before = dict(state)
    overrides_before = dict(app.dependency_overrides)
    try:
        yield
    finally:
        left = app.dependency_overrides.keys() - overrides_before.keys()
        removed = overrides_before.keys() - app.dependency_overrides.keys()
        state.clear()
        state.update(state_before)
        app.dependency_overrides.clear()
        app.dependency_overrides.update(overrides_before)
        app.middleware_stack = middleware_stack
        if left:
            problems.append(f"the test left dependency overrides behind: {sorted(map(repr, left))}")
        if removed:
            problems.append(f"the test removed dependency overrides: {sorted(map(repr, removed))}")


@asynccontextmanager
async def client_with_sessions(
    app: FastAPI,
    sessions: AbstractAsyncContextManager[object],
    *,
    lifespans: LifespanRegistry,
    allowed_thread_prefixes: tuple[str, ...],
    raise_server_exceptions: bool = True,
) -> AsyncGenerator[KwikClient, None]:
    """
    Yield a client of `app` for one test, inside the block `sessions`, which sets the application's session factory.

    `bound_client` and `client_on_a_clone` share it. The code of the application's lifespan keeps the factory that was
    there before. When the block exits, the application is put back to what it was, and the test fails if it left
    dependency overrides, threads or asyncio tasks behind.
    """
    # Before the sessions are set: the startup sets a session factory of its own, and with that one in place the
    # commits of the application would be on the worker's database. A clone of that has what the startup writes.
    await lifespans.start(app, allowed_thread_prefixes=allowed_thread_prefixes)
    problems: list[str] = []
    own_sessions = getattr(app.state, "SessionLocal", None)
    with _restored(app, problems):
        async with sessions:
            if own_sessions is not None:
                app.state.SessionLocal = _SessionsOfATest(own_sessions, app.state.SessionLocal)
            leaks = _LeakCheck(lifespans, allowed_thread_prefixes)
            try:
                async with aclosing(KwikClient(app, raise_server_exceptions=raise_server_exceptions)) as client:
                    yield client
            finally:
                # While the sessions are set: a request that the test left running may open one only now, and with
                # the application's own factory its commit would be on the worker's database.
                with anyio.CancelScope(shield=True):
                    problems += await leaks.problems()
    if problems:
        pytest.fail("\n".join(problems), pytrace=False)


@asynccontextmanager
async def bound_client(
    app: FastAPI,
    session: KwikAsyncSession,
    *,
    lifespans: LifespanRegistry,
    allowed_thread_prefixes: tuple[str, ...],
    raise_server_exceptions: bool = True,
) -> AsyncGenerator[KwikClient, None]:
    """
    Yield a client of `app` for one test, with the application's sessions on the connection of `session`.

    The `client` fixture is this, for `kwik_app`; a test that needs a second application makes a fixture with it.
    Without `raise_server_exceptions` an exception of the application becomes the 500 response. When the block exits,
    the application is put back to what it was, and the test fails if it left dependency overrides, threads or asyncio
    tasks behind.
    """
    async with client_with_sessions(
        app,
        bind_app_sessions(app, session),
        lifespans=lifespans,
        allowed_thread_prefixes=allowed_thread_prefixes,
        raise_server_exceptions=raise_server_exceptions,
    ) as client:
        client._bind(session)  # noqa: SLF001 - the fixture's side of the client
        yield client


@pytest.fixture(scope="session")
async def _kwik_lifespans(
    kwik_schema: None,  # noqa: ARG001 - so that the lifespans stop before the tables are dropped
    engine_registry: weakref.WeakSet[Engine | AsyncEngine],  # noqa: ARG001 - it has the engines the lifespans create
) -> AsyncGenerator[LifespanRegistry, None]:
    """Hold the lifespans of the worker's applications; at the end of the test session, stop and check them."""
    lifespans = LifespanRegistry()
    try:
        yield lifespans
    finally:
        await lifespans.stop_all()


@pytest.fixture(scope="session")
def auth_store() -> InMemoryAuthSessionStore:
    """
    Return the auth session store the default `kwik_app` is configured with.

    Only `kwik_app` requests it: an application that overrides `kwik_app` and has a store of its own ignores it.
    """
    return InMemoryAuthSessionStore()


@pytest.fixture(scope="session")
def kwik_app(settings: BaseKwikSettings, auth_store: InMemoryAuthSessionStore) -> Kwik:
    """
    Return the application `client` sends requests to; override it with your own.

    It is a `Kwik` with kwik's built-in routes and auth sessions.
    """
    return Kwik(settings=settings, api_router=api_router, auth_session_store=auth_store)


@pytest.fixture(scope="session")
def kwik_allowed_thread_prefixes() -> tuple[str, ...]:
    """Return the name prefixes of threads a test may leave running; override to add your own."""
    return DEFAULT_ALLOWED_THREAD_PREFIXES


@pytest.fixture
async def client(
    kwik_app: Kwik,
    session: KwikAsyncSession,
    _kwik_lifespans: LifespanRegistry,
    kwik_allowed_thread_prefixes: tuple[str, ...],
) -> AsyncGenerator[KwikClient, None]:
    """
    Yield a client of `kwik_app` whose requests run on the connection of the test's `session`.

    The application has sessions of its own there: the test sees what a request committed, and all of it is rolled back
    with `session`. Before each request the test fails if `session` has changes that are not flushed; after each, also
    a failed or cancelled one, the objects `session` holds are read again. Requests cannot overlap, as they share the
    connection. A cancellation inside a running statement leaves `session` unusable. `KwikClient` has the details.

    What the test changes on the application is put back afterwards, and the test fails if it leaves dependency
    overrides, threads or asyncio tasks behind.
    """
    async with bound_client(
        kwik_app.app,
        session,
        lifespans=_kwik_lifespans,
        allowed_thread_prefixes=kwik_allowed_thread_prefixes,
    ) as client:
        yield client


@pytest.fixture(scope="session")
def sync_engine(
    settings: BaseKwikSettings,
    kwik_schema: None,  # noqa: ARG001 - the tables
    engine_registry: weakref.WeakSet[Engine | AsyncEngine],  # noqa: ARG001 - kwik's factory adds the engine to it
) -> Generator[Engine, None, None]:
    """Return a sync engine for the test database, for code that stays sync."""
    engine = create_engine(settings)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def sync_session(
    sync_engine: Engine,
    admin_user: User,  # noqa: ARG001 - the baseline
    regular_user: User,  # noqa: ARG001 - the baseline
) -> Generator[Session, None, None]:
    """
    Yield a sync session whose work, commits included, is rolled back after the test, for code that stays sync.

    It has a connection and a transaction of its own: it does not see what the test's `session` flushed, nor the other
    way round. A statement that waits for a row the test's session has locked fails after five seconds.
    """
    with rolled_back_sync_session(sync_engine) as session:
        yield session


class _SiblingBlock:
    """The block of `sibling_session`: `joined_session`, with an error of its own for a second entry."""

    def __init__(self, session: KwikAsyncSession) -> None:
        """Prepare a sibling of `session`."""
        self._block = joined_session(session)
        self._entered = False

    async def __aenter__(self) -> KwikAsyncSession:
        """Return the sibling."""
        if self._entered:
            msg = (
                "sibling_session can be entered once per test: keep to one block, and commit or roll back the "
                "session between its steps"
            )
            raise RuntimeError(msg)
        self._entered = True
        return await self._block.__aenter__()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool | None:
        """Close the sibling."""
        return await self._block.__aexit__(exc_type, exc_value, traceback)


@pytest.fixture
def sibling_session(session: KwikAsyncSession) -> AbstractAsyncContextManager[KwikAsyncSession]:
    """
    Return a second session on the test's connection: ``async with sibling_session as other:``.

    It sees what `session` flushed, as the application's sessions do, and what it commits is rolled back with the
    test, or by a later ``session.rollback()`` when `session` was in a transaction already. What it has not committed
    when the block ends is discarded. The block can be entered once.

    The two sessions share one connection, where a transaction that begins later must end first. So commit or roll back
    `other`, whose first statement or flush begins a transaction, before `session` or `client` is used again: until
    then a request, and any statement, flush, `connection()`, commit or rollback of `session`, fails the test at once.
    A flush does so even if its only change assigns the value an attribute has already. Not seen are statements on a
    connection that `session.connection()` returned before, and other sessions that the test itself takes from the
    application.

    Before a request, `other` may have no changes that are not flushed; while the request runs, only its own code can
    use `other`; and after it the objects `other` holds are read again. All of this is as for `session`.
    """
    return _SiblingBlock(session)
