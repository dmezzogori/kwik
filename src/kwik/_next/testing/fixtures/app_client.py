"""
The application and client fixtures of the kwik testing plugin, and the sync and second sessions of a test.

- `kwik_app`: the application under test; override it with your own.
- `auth_store`: the auth session store of the default `kwik_app`, which alone requests it.
- `client`: a `KwikClient` for `kwik_app`, bound to the test's `session`.
- `kwik_allowed_thread_prefixes`: names of threads a test may leave running.
- `sync_engine`/`sync_session`: a sync engine on the test database, and a rolled-back session on it.
- `sibling_session`: a second async session on the test's connection.

An application's lifespan runs once per worker: `LifespanRegistry` starts it for the first test whose `client` uses the
application, and stops it at the end of the test session, while the tables still exist.
"""

from __future__ import annotations

import asyncio
import threading
from contextlib import aclosing, asynccontextmanager, contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING

import pytest
from fastapi import APIRouter

from kwik._next.applications import Kwik
from kwik._next.auth import InMemoryAuthSessionStore
from kwik._next.testing.client import KwikClient
from kwik._next.testing.fixtures.transactions import bind_app_sessions, joined_session, rolled_back_sync_session
from kwik._next.testing.lifespan import LifespanTask
from kwik.database import create_engine
from kwik.testing._threads import DEFAULT_ALLOWED_THREAD_PREFIXES

if TYPE_CHECKING:
    import weakref
    from collections.abc import AsyncGenerator, Generator
    from contextlib import AbstractAsyncContextManager

    from fastapi import FastAPI
    from sqlalchemy.engine import Engine
    from sqlalchemy.ext.asyncio import AsyncEngine
    from sqlalchemy.orm import Session

    from kwik.database import KwikAsyncSession
    from kwik.models import User
    from kwik.settings import BaseKwikSettings

# How long a thread or task that a test started may still take to end after the test, and how often that is checked,
# in seconds. Only a test that left something running waits.
_LEAK_GRACE = 0.2
_LEAK_POLL = 0.01

# True in a lifespan started by a `LifespanRegistry`, and so in every task the lifespan starts, at any time.
_in_lifespan: ContextVar[bool] = ContextVar("kwik_in_lifespan", default=False)


class LifespanRegistry:
    """
    The running lifespan of every application the tests of a worker used, started on first use.

    `threads` holds the threads that were started while a lifespan started.
    """

    def __init__(self) -> None:
        """Create a registry without lifespans."""
        self._lifespans: dict[FastAPI, LifespanTask] = {}
        self.threads: set[threading.Thread] = set()

    async def start(self, app: FastAPI) -> None:
        """Run the startup of `app`, unless its lifespan runs already; one that failed is tried again."""
        if app in self._lifespans:
            return
        lifespan = LifespanTask(app)
        before = set(threading.enumerate())
        token = _in_lifespan.set(True)
        try:
            await lifespan.start()
        finally:
            _in_lifespan.reset(token)
            self.threads |= set(threading.enumerate()) - before
        self._lifespans[app] = lifespan

    async def stop_all(self) -> None:
        """
        Run every shutdown, the last started first, and forget the lifespans.

        Every lifespan is stopped, also when one fails. One failure is raised as it is, several in an `ExceptionGroup`.
        """
        errors: list[Exception] = []
        while self._lifespans:
            _, lifespan = self._lifespans.popitem()
            try:
                await lifespan.stop()
            except Exception as error:  # noqa: BLE001 - every lifespan is stopped before the failures are raised
                errors.append(error)
        if len(errors) == 1:
            raise errors[0]
        if errors:
            msg = "stopping the lifespans of the applications failed"
            raise ExceptionGroup(msg, errors)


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
        await self._wait(_LEAK_GRACE)
        problems: list[str] = []
        threads, tasks = self._running_threads(), self._running_tasks()
        if threads:
            names = sorted(thread.name for thread in threads)
            problems.append(f"the test started threads that are still running: {names}")
        if tasks:
            names = sorted(f"{task.get_name()} ({_coroutine_name(task)})" for task in tasks)
            problems.append(f"the test started asyncio tasks that are still pending: {names}")
            for task in tasks:
                task.cancel()
            await asyncio.wait(tasks, timeout=_LEAK_GRACE)
        return problems

    async def _wait(self, seconds: float) -> None:
        """Return when nothing the test started runs any more, or after `seconds`."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + seconds
        while (self._running_threads() or self._running_tasks()) and loop.time() < deadline:  # noqa: ASYNC110 - no event
            await asyncio.sleep(_LEAK_POLL)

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
        return [
            task
            for task in asyncio.all_tasks()
            if task not in known and not task.get_context().get(_in_lifespan, False)
        ]


def _coroutine_name(task: asyncio.Task[object]) -> str:
    """Return the qualified name of the coroutine a task runs."""
    coroutine = task.get_coro()
    return getattr(coroutine, "__qualname__", repr(coroutine))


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
async def bound_client(
    app: FastAPI,
    session: KwikAsyncSession,
    *,
    lifespans: LifespanRegistry,
    allowed_thread_prefixes: tuple[str, ...],
) -> AsyncGenerator[KwikClient, None]:
    """
    Yield a client of `app` for one test, with the application's sessions on the connection of `session`.

    The `client` fixture is this, for `kwik_app`; a test that needs a second application makes a fixture with it.
    When the block exits, the application is put back to what it was, and the test fails if it left dependency
    overrides, threads or asyncio tasks behind.
    """
    # Before the sessions are bound: the startup sets a session factory of its own, and with that one in place the
    # commits of the application would be real.
    await lifespans.start(app)
    problems: list[str] = []
    leaks = _LeakCheck(lifespans, allowed_thread_prefixes)
    with _restored(app, problems):
        async with bind_app_sessions(app, session), aclosing(KwikClient(app)) as client:
            client._bind(session)  # noqa: SLF001 - the fixture's side of the client
            yield client
    problems += await leaks.problems()
    if problems:
        pytest.fail("\n".join(problems), pytrace=False)


@pytest.fixture(scope="session")
async def _kwik_lifespans(
    kwik_schema: None,  # noqa: ARG001 - so that the lifespans stop before the tables are dropped
    engine_registry: weakref.WeakSet[Engine | AsyncEngine],  # noqa: ARG001 - it has the engines the lifespans create
) -> AsyncGenerator[LifespanRegistry, None]:
    """Hold the lifespans of the worker's applications, and stop them at the end of the test session."""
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
    """Return the application `client` sends requests to: a `Kwik` with auth sessions; override it with your own."""
    # Without endpoints until kwik's own API router is complete in 2.0.
    return Kwik(settings=settings, api_router=APIRouter(), auth_session_store=auth_store)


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
    with `session`. Before each request the test fails if `session` has changes that are not flushed; after each, the
    objects `session` holds are read again. What the test changes on the application is put back afterwards, and the
    test fails if it leaves dependency overrides, threads or asyncio tasks behind.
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


@pytest.fixture
def sibling_session(session: KwikAsyncSession) -> AbstractAsyncContextManager[KwikAsyncSession]:
    """
    Return a second session on the test's connection: ``async with sibling_session as other:``.

    It sees what `session` flushed, as the application's sessions do, and what it commits is rolled back with the
    test. The block can be entered once.
    """
    return joined_session(session)
