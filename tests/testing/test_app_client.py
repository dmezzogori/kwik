"""
Tests for what the `client` fixture does around a test, for the lifespans behind it, and for the sync fixtures.

An application's lifespan runs once per worker, before its sessions are bound to a test; what a test changes on the
application is put back; and a test that leaves dependency overrides, threads or asyncio tasks behind fails.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
from contextlib import asynccontextmanager, suppress
from http import HTTPStatus
from typing import TYPE_CHECKING

import anyio
import pytest
from fastapi import FastAPI
from sqlalchemy import text

from kwik.api.api import api_router
from kwik.applications import Kwik
from kwik.auth import InMemoryLoginLimiter
from kwik.models import Role
from kwik.security import decode_token
from kwik.testing import IdentityAwareTestClient
from kwik.testing.fixtures import DEFAULT_ALLOWED_THREAD_PREFIXES
from kwik.testing.fixtures.app_client import LifespanRegistry, bound_client
from tests.testing.inner_run import LIMIT_SECONDS
from tests.testing.role_app import (
    CRASH_PATH,
    HEALTH_PATH,
    HEALTHY,
    ROLES_PATH,
    count_roles,
    count_roles_outside,
    role_application,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Generator
    from contextlib import AbstractAsyncContextManager

    from sqlalchemy.engine import Engine
    from sqlalchemy.ext.asyncio import AsyncEngine
    from sqlalchemy.orm import Session

    from kwik.auth import InMemoryAuthSessionStore, PasswordReset
    from kwik.database import KwikAsyncSession
    from kwik.models import User
    from kwik.settings import BaseKwikSettings
    from kwik.testing.client import KwikClient

    type Bind = Callable[..., AbstractAsyncContextManager[KwikClient]]

ROLE_NAME = "kwik-test-app-client"
SYNC_ROLE_NAME = "kwik-test-sync-session"
SIBLING_ROLE_NAME = "kwik-test-sibling-session"
LOST_ROLE_NAME = "kwik-test-lost"
THREAD_NAME = "kwik-test-thread"
STARTUP = "startup"
SHUTDOWN = "shutdown"
FAILURE = "the lifespan failed"
LOCK_TIMEOUT = "5s"
NO_ROLE = 0
ONE_ROLE = 1


def recording_app(events: list[str], *, name: str = "", fail_at: str | None = None) -> FastAPI:
    """Return an application whose lifespan appends `<name>startup` and `<name>shutdown` to `events`, or fails there."""

    def record(event: str) -> None:
        events.append(f"{name}{event}")
        if event == fail_at:
            raise RuntimeError(f"{name}{FAILURE}")  # noqa: EM102 - the name tells the failures apart

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
        record(STARTUP)
        yield
        record(SHUTDOWN)

    return FastAPI(lifespan=lifespan)


@pytest.fixture
async def lifespans() -> AsyncGenerator[LifespanRegistry, None]:
    """Return an empty registry of lifespans, stopped after the test."""
    registry = LifespanRegistry()
    yield registry
    await registry.stop_all()


@pytest.fixture
def bind(session: KwikAsyncSession, lifespans: LifespanRegistry) -> Bind:
    """Return a function that binds a client of an application to the test's session, as the fixture does."""

    def bind_client(
        app: FastAPI,
        *,
        allowed_thread_prefixes: tuple[str, ...] = DEFAULT_ALLOWED_THREAD_PREFIXES,
        **options: bool,
    ) -> AbstractAsyncContextManager[KwikClient]:
        return bound_client(
            app, session, lifespans=lifespans, allowed_thread_prefixes=allowed_thread_prefixes, **options
        )

    return bind_client


@pytest.fixture
def start_thread() -> Generator[Callable[[str], threading.Thread], None, None]:
    """Return a function that starts a thread with a given name, which runs until the test is over."""
    release = threading.Event()
    threads: list[threading.Thread] = []

    def start(name: str) -> threading.Thread:
        thread = threading.Thread(name=name, target=release.wait)
        thread.start()
        threads.append(thread)
        return thread

    try:
        yield start
    finally:
        release.set()
        for thread in threads:
            thread.join()


async def test_the_default_application_checks_the_sessions_of_auth_store(
    client: KwikClient,
    kwik_app: Kwik,
    auth_store: InMemoryAuthSessionStore,
    settings: BaseKwikSettings,
    admin_user: User,
) -> None:
    """Without an override, `client` calls a `Kwik` whose store is the `auth_store` fixture's."""
    assert client.app is kwik_app.app

    issued = await IdentityAwareTestClient(client).token_for(admin_user)

    session_id = decode_token(token=issued, settings=settings).sid
    assert session_id is not None
    assert await auth_store.get(session_id) is not None


async def test_the_lifespan_starts_before_the_sessions_are_bound(
    bind: Bind, settings: BaseKwikSettings, session: KwikAsyncSession, engine: AsyncEngine, admin_user: User
) -> None:
    """The first client of an application starts its lifespan, whose session factory must not replace the test's."""
    app = role_application(settings).app

    async with bind(app) as client:
        assert app.state.settings is settings
        # Checked before the request: with the factory of the lifespan its commit would be real.
        assert app.state.SessionLocal.kw["bind"] is session.info["kwik_connection"]
        await client.post(ROLES_PATH, params={"name": ROLE_NAME, "creator_id": admin_user.id})
        assert await count_roles(session, ROLE_NAME) == ONE_ROLE
        assert await count_roles_outside(engine, ROLE_NAME) == NO_ROLE

    assert app.state.SessionLocal.kw["bind"] is not session.info["kwik_connection"]


async def test_the_client_of_an_application_can_return_the_response_of_a_failure(
    bind: Bind, settings: BaseKwikSettings, session: KwikAsyncSession, engine: AsyncEngine, admin_user: User
) -> None:
    """A fixture of an application asks for it; the client is bound to the test like the other one."""
    role = Role(name=ROLE_NAME, is_active=True, creator_user_id=admin_user.id)
    session.add(role)
    await session.flush()

    async with bind(role_application(settings).app, raise_server_exceptions=False) as client:
        response = await client.put(f"{CRASH_PATH}/{role.id}", params={"name": SIBLING_ROLE_NAME})

    assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
    assert role.name == SIBLING_ROLE_NAME
    assert await count_roles_outside(engine, SIBLING_ROLE_NAME) == NO_ROLE


async def test_the_lifespan_runs_once_for_all_the_tests_of_a_worker(bind: Bind, lifespans: LifespanRegistry) -> None:
    """A second client of the application finds the lifespan running; it stops with the registry."""
    events: list[str] = []
    app = recording_app(events)

    for _ in range(2):
        async with bind(app) as client:
            assert client.app is app
            assert events == [STARTUP]

    await lifespans.stop_all()
    assert events == [STARTUP, SHUTDOWN]


async def test_each_application_has_its_own_lifespan_and_the_last_stops_first(lifespans: LifespanRegistry) -> None:
    """Two applications give two lifespans, stopped in the reverse order."""
    events: list[str] = []
    for name in ("first ", "second "):
        await lifespans.start(recording_app(events, name=name))

    await lifespans.stop_all()

    assert events == ["first startup", "second startup", "second shutdown", "first shutdown"]


async def test_a_failed_startup_is_raised_and_tried_again(bind: Bind) -> None:
    """Each test that asks for the client gets the failure, and not a client of an application that never started."""
    events: list[str] = []
    app = recording_app(events, fail_at=STARTUP)

    for _ in range(2):
        with pytest.raises(RuntimeError, match=FAILURE):
            async with bind(app):
                pytest.fail("the client must not be given")

    assert events == [STARTUP, STARTUP]
    assert not hasattr(app.state, "SessionLocal")


async def test_every_lifespan_is_stopped_when_one_fails() -> None:
    """One failure is raised as it is, several as a group, after all the lifespans were stopped."""
    events: list[str] = []
    registry = LifespanRegistry()
    await registry.start(recording_app(events, name="first "))
    await registry.start(recording_app(events, name="second ", fail_at=SHUTDOWN))
    with pytest.raises(RuntimeError, match=f"second {FAILURE}"):
        await registry.stop_all()
    assert "first shutdown" in events

    for name in ("third ", "fourth "):
        await registry.start(recording_app(events, name=name, fail_at=SHUTDOWN))
    with pytest.raises(ExceptionGroup) as raised:
        await registry.stop_all()
    assert [str(error) for error in raised.value.exceptions] == [f"fourth {FAILURE}", f"third {FAILURE}"]


async def test_a_lifespan_that_crashed_fails_the_next_client(bind: Bind) -> None:
    """A lifespan that ended after its startup is not running: the crash comes out once, and then it starts anew."""
    events: list[str] = []
    tasks: list[asyncio.Task[object] | None] = []
    crash = asyncio.Event()

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
        async def fail_when_told() -> None:
            await crash.wait()
            raise ValueError(FAILURE)

        events.append(STARTUP)
        tasks.append(asyncio.current_task())
        async with anyio.create_task_group() as group:
            group.start_soon(fail_when_told)
            yield
            group.cancel_scope.cancel()

    app = FastAPI(lifespan=lifespan)
    async with bind(app):
        crash.set()
        await asyncio.wait(tasks)

    with pytest.raises(ExceptionGroup) as raised:
        async with bind(app):
            pytest.fail("the client must not be given")
    assert [str(error) for error in raised.value.exceptions] == [FAILURE]

    crash.clear()
    async with bind(app) as client:
        assert client.app is app
    assert events == [STARTUP, STARTUP]


async def test_a_lifespan_that_ended_by_itself_starts_anew(bind: Bind) -> None:
    """A lifespan that swallows its crash has ended all the same, and the next client needs a running one."""
    events: list[str] = []
    tasks: list[asyncio.Task[object] | None] = []
    crash = asyncio.Event()

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
        async def fail_when_told() -> None:
            await crash.wait()
            raise ValueError(FAILURE)

        events.append(STARTUP)
        tasks.append(asyncio.current_task())
        with suppress(ExceptionGroup):
            async with anyio.create_task_group() as group:
                group.start_soon(fail_when_told)
                yield
                group.cancel_scope.cancel()

    app = FastAPI(lifespan=lifespan)
    async with bind(app):
        crash.set()
        await asyncio.wait(tasks)
    crash.clear()

    async with bind(app):
        assert events == [STARTUP, STARTUP]


def app_leaking_a_thread(start_thread: Callable[[str], threading.Thread], name: str, when: str) -> FastAPI:
    """Return an application that starts a thread at `when`, its startup or its shutdown, which outlives it."""

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
        if when == STARTUP:
            start_thread(name)
        yield
        if when == SHUTDOWN:
            start_thread(name)

    return FastAPI(lifespan=lifespan)


async def test_exit_reports_the_threads_of_every_app(start_thread: Callable[[str], threading.Thread]) -> None:
    """Each application's leaked thread is reported, not only the first one found."""
    registry = LifespanRegistry()
    await registry.start(app_leaking_a_thread(start_thread, "leaky-first", STARTUP))
    await registry.start(app_leaking_a_thread(start_thread, "leaky-second", SHUTDOWN))

    with pytest.raises(ExceptionGroup) as raised:
        await registry.stop_all()

    messages = [str(error) for error in raised.value.exceptions]
    assert any("leaky-first" in message for message in messages)
    assert any("leaky-second" in message for message in messages)


async def test_exit_reports_and_cancels_the_tasks_of_an_application() -> None:
    """A task that the lifespan started, or one of its tasks did, must end with it."""
    tasks: list[asyncio.Task[object]] = []

    async def outlive_the_lifespan() -> None:
        await asyncio.Event().wait()

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
        tasks.append(asyncio.create_task(outlive_the_lifespan()))
        yield

    registry = LifespanRegistry()
    await registry.start(FastAPI(lifespan=lifespan))

    with pytest.raises(AssertionError, match="outlive_the_lifespan"):
        await registry.stop_all()

    assert tasks[0].cancelled()


async def test_exit_waits_for_what_is_about_to_end() -> None:
    """A task that the shutdown cancelled, without waiting for it, may take its last step after the lifespan."""
    tasks: list[asyncio.Task[object]] = []

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
        async def end_slowly() -> None:
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0.02)

        tasks.append(asyncio.create_task(end_slowly()))
        await asyncio.sleep(0)
        yield
        tasks[0].cancel()

    registry = LifespanRegistry()
    await registry.start(FastAPI(lifespan=lifespan))

    await registry.stop_all()

    assert tasks[0].done()


async def test_exit_allows_the_threads_the_tests_of_the_application_allow(
    bind: Bind, lifespans: LifespanRegistry, start_thread: Callable[[str], threading.Thread]
) -> None:
    """The prefixes a client was made with hold for the end of the application's lifespan too."""
    app = app_leaking_a_thread(start_thread, THREAD_NAME, STARTUP)
    async with bind(app, allowed_thread_prefixes=(*DEFAULT_ALLOWED_THREAD_PREFIXES, "kwik-test")):
        pass

    await lifespans.stop_all()


async def test_what_a_test_changes_on_the_application_is_put_back(bind: Bind, settings: BaseKwikSettings) -> None:
    """The state, a replaced override and the middleware stack are those of before, and the client is closed."""
    app = role_application(settings).app

    async def dependency() -> None:
        """Stand for a dependency of the application."""

    async def original() -> None:
        """Stand for an override the application comes with."""

    app.dependency_overrides[dependency] = original
    async with bind(app) as client:
        assert (await client.get(HEALTH_PATH)).json() == HEALTHY
        stack = app.middleware_stack
        store = app.state.auth_session_store
        app.state.auth_session_store = object()
        app.state.added = "by the test"
        app.dependency_overrides[dependency] = dependency
        app.middleware_stack = None

    assert app.state.auth_session_store is store
    assert not hasattr(app.state, "added")
    assert app.dependency_overrides == {dependency: original}
    assert app.middleware_stack is stack
    with pytest.raises(RuntimeError, match="closed"):
        await client.get(HEALTH_PATH)


async def test_an_override_left_behind_fails_the_test(bind: Bind) -> None:
    """The failure names the dependency, and the override is gone for the next test."""
    app = FastAPI()

    async def left_dependency() -> None:
        """Stand for a dependency the test overrides."""

    with pytest.raises(pytest.fail.Exception, match=r"left dependency overrides behind.*left_dependency"):
        async with bind(app):
            app.dependency_overrides[left_dependency] = left_dependency

    assert app.dependency_overrides == {}


async def test_an_override_that_was_removed_fails_the_test(bind: Bind) -> None:
    """An override of the application itself must survive a test; it is put back."""
    app = FastAPI()

    async def own_dependency() -> None:
        """Stand for a dependency the application overrides."""

    app.dependency_overrides[own_dependency] = own_dependency
    with pytest.raises(pytest.fail.Exception, match=r"removed dependency overrides.*own_dependency"):
        async with bind(app):
            app.dependency_overrides.clear()

    assert app.dependency_overrides == {own_dependency: own_dependency}


async def test_a_thread_left_running_fails_the_test(
    bind: Bind, start_thread: Callable[[str], threading.Thread]
) -> None:
    """A thread that was started during the test and still runs is named; one from before is not."""
    start_thread("from-before")

    with pytest.raises(pytest.fail.Exception, match=f"{THREAD_NAME}.*kwik_allowed_thread_prefixes") as raised:
        async with bind(FastAPI()):
            start_thread(THREAD_NAME)

    assert "from-before" not in str(raised.value)


async def test_a_thread_with_an_allowed_prefix_may_keep_running(
    bind: Bind, start_thread: Callable[[str], threading.Thread]
) -> None:
    """The prefixes the application allows are compared with the start of the name."""
    async with bind(FastAPI(), allowed_thread_prefixes=(*DEFAULT_ALLOWED_THREAD_PREFIXES, "kwik-test")):
        thread = start_thread(THREAD_NAME)
        await anyio.to_thread.run_sync(bool)

    assert thread.is_alive()


async def test_a_task_left_running_fails_the_test_and_is_cancelled(bind: Bind) -> None:
    """The failure names the coroutine, and the task does not reach the next test."""

    async def wait_forever() -> None:
        await asyncio.Event().wait()

    with pytest.raises(pytest.fail.Exception, match="wait_forever"):
        async with bind(FastAPI()):
            task = asyncio.create_task(wait_forever())

    assert task.cancelled()


async def test_a_task_that_ignores_its_cancellation_can_write_for_real(bind: Bind) -> None:
    """It outlives the sessions of the test, and the failure says what that means."""
    release = asyncio.Event()

    async def go_on() -> None:
        while not release.is_set():
            with contextlib.suppress(asyncio.CancelledError):
                await release.wait()

    try:
        with pytest.raises(pytest.fail.Exception, match=r"may now write to the worker's database: .*go_on") as raised:
            async with bind(FastAPI()):
                tasks = [asyncio.create_task(go_on()), asyncio.create_task(asyncio.Event().wait())]
    finally:
        release.set()

    await tasks[0]
    assert str(raised.value).count("Event.wait") == 1


async def test_a_task_that_is_about_to_end_passes(bind: Bind) -> None:
    """A task that was cancelled, or needs a last step, may end right after the test."""
    async with bind(FastAPI()):
        cancelled = asyncio.create_task(asyncio.Event().wait())
        last_step = asyncio.create_task(asyncio.sleep(0))
        await asyncio.sleep(0)
        cancelled.cancel()

    assert cancelled.done()
    assert last_step.done()


async def test_the_tasks_and_threads_of_a_lifespan_pass(
    bind: Bind, start_thread: Callable[[str], threading.Thread]
) -> None:
    """A task a lifespan starts, at its startup or during a test, and a thread of its startup are not the test's."""
    requested = asyncio.Event()
    started = asyncio.Event()

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
        start_thread(THREAD_NAME)
        async with anyio.create_task_group() as group:

            async def start_another() -> None:
                await requested.wait()
                group.start_soon(anyio.sleep_forever)
                started.set()

            group.start_soon(start_another)
            yield
            group.cancel_scope.cancel()

    async with bind(FastAPI()), bind(FastAPI(lifespan=lifespan)):
        requested.set()
        await started.wait()
        await asyncio.sleep(0)


async def test_all_that_a_test_left_is_in_one_failure(
    bind: Bind, start_thread: Callable[[str], threading.Thread]
) -> None:
    """The failure lists the overrides, the threads and the tasks together."""
    app = FastAPI()
    tasks: list[asyncio.Task[object]] = []

    async def left_dependency() -> None:
        """Stand for a dependency the test overrides."""

    async def leave_all_behind() -> None:
        async with bind(app):
            app.dependency_overrides[left_dependency] = left_dependency
            start_thread(THREAD_NAME)
            tasks.append(asyncio.create_task(asyncio.Event().wait()))

    with pytest.raises(pytest.fail.Exception) as raised:
        await leave_all_behind()

    message = str(raised.value)
    assert "left_dependency" in message
    assert THREAD_NAME in message
    assert "Event.wait" in message


# The last test runs after three that fail, one of them cancelled, each with something left behind.
AFTER_FAILURES = """
import asyncio
import threading

import pytest
from sqlalchemy import text

RENAME = text("UPDATE users SET name = name WHERE email = 'regular@example.com'")
release = threading.Event()
tasks = []


@pytest.fixture(scope="module", autouse=True)
def end_threads():
    yield
    release.set()


async def test_failed(client, sync_session):
    sync_session.execute(RENAME)
    threading.Thread(name="left-by-failed", target=release.wait).start()
    raise AssertionError("failed on purpose")


async def test_cancelled(client, sync_session):
    sync_session.execute(RENAME)
    tasks.append(asyncio.create_task(asyncio.Event().wait(), name="left-by-cancelled"))
    asyncio.current_task().cancel()
    await asyncio.sleep(1)


def test_failed_without_a_loop(sync_session):
    sync_session.execute(RENAME)
    raise AssertionError("failed on purpose")


async def test_the_next_one(client, session, sync_engine):
    assert sync_engine.pool.checkedout() == 0
    await session.execute(text("SET LOCAL lock_timeout = '1s'"))
    await session.execute(RENAME)
"""


def test_checks_and_clean_up_run_after_a_failed_and_a_cancelled_test(inner_project: pytest.Pytester) -> None:
    """What a failed or cancelled test left is reported besides its failure, and its sync session is rolled back."""
    inner_project.makepyfile(AFTER_FAILURES)

    result = inner_project.runpytest_subprocess("-p", "no:cacheprovider", timeout=LIMIT_SECONDS)

    result.assert_outcomes(passed=1, failed=3, errors=2)
    result.stdout.fnmatch_lines(["*left-by-failed*"])
    result.stdout.fnmatch_lines(["*left-by-cancelled*"])


# The first two tests end while a request is running that has not opened its session yet.
REQUESTS_LEFT_BEHIND = """
import asyncio

import pytest
from fastapi import APIRouter, Request
from sqlalchemy import delete, select

from kwik.applications import Kwik
from kwik.models import Role

NAME = "kwik-test-commit:left-behind"
router = APIRouter()
requests = []


@router.post("/late")
async def add_role_late(request: Request, creator_id: int) -> None:
    request.app.state.started.set()
    await asyncio.sleep(0.01)
    async with request.app.state.SessionLocal() as session:
        session.add(Role(name=NAME, is_active=True, creator_user_id=creator_id))
        await session.commit()


@pytest.fixture(scope="session")
def kwik_app(settings):
    return Kwik(settings=settings, api_router=router)


async def leave_a_request(client, admin_user):
    client.app.state.started = asyncio.Event()
    requests.append(asyncio.create_task(client.post("/api/v1/late", params={"creator_id": admin_user.id})))
    await client.app.state.started.wait()


async def test_failed(client, admin_user):
    await leave_a_request(client, admin_user)
    raise AssertionError("failed on purpose")


async def test_passed(client, admin_user):
    await leave_a_request(client, admin_user)


async def test_the_next_one(client, session, engine):
    try:
        assert [request.result().status_code for request in requests] == [200, 200]
        assert (await session.scalars(select(Role).where(Role.name == NAME))).all() == []
    finally:
        async with engine.begin() as connection:
            await connection.execute(delete(Role).where(Role.name == NAME))
"""


def test_a_request_left_behind_commits_nothing_for_real(inner_project: pytest.Pytester) -> None:
    """It may end right after the test, failed or not, and has the sessions of that test until then."""
    inner_project.makepyfile(REQUESTS_LEFT_BEHIND)

    result = inner_project.runpytest_subprocess("-p", "no:cacheprovider", timeout=LIMIT_SECONDS)

    result.assert_outcomes(failed=1, passed=2)
    result.stdout.fnmatch_lines(["*failed on purpose*"])


async def test_a_task_left_behind_is_cancelled_while_the_sessions_are_bound(
    bind: Bind, settings: BaseKwikSettings
) -> None:
    """What it does then still goes to the test, also when the block ends with an exception."""
    app = role_application(settings).app
    factories: list[object] = []

    async def use_a_session_at_the_end() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            factories.append(app.state.SessionLocal)

    async def leave_it_behind() -> None:
        async with bind(app):
            factories.append(app.state.SessionLocal)
            task = asyncio.create_task(use_a_session_at_the_end())
            await asyncio.sleep(0)
            assert not task.done()
            raise ZeroDivisionError

    with pytest.raises(ZeroDivisionError):
        await leave_it_behind()

    bound, at_the_end = factories
    assert at_the_end is bound


async def test_sync_session_is_a_transaction_of_its_own(
    sync_session: Session, session: KwikAsyncSession, admin_user: User, engine: AsyncEngine
) -> None:
    """It does not see what the test flushed, the test does not see what it commits, and nothing is persisted."""
    session.add(Role(name=ROLE_NAME, is_active=True, creator_user_id=admin_user.id))
    await session.flush()
    sync_session.add(Role(name=SYNC_ROLE_NAME, is_active=True, creator_user_id=admin_user.id))
    sync_session.commit()

    assert sync_session.query(Role).filter_by(name=ROLE_NAME).count() == NO_ROLE
    assert sync_session.query(Role).filter_by(name=SYNC_ROLE_NAME).count() == ONE_ROLE
    assert await count_roles(session, SYNC_ROLE_NAME) == NO_ROLE
    assert await count_roles_outside(engine, SYNC_ROLE_NAME) == NO_ROLE


def test_sync_session_does_not_wait_for_a_lock_for_ever(sync_session: Session, sync_engine: Engine) -> None:
    """Its connection gives up on a lock after five seconds, also after a rollback; other connections keep theirs."""
    show = text("SHOW lock_timeout")
    assert sync_session.scalar(show) == LOCK_TIMEOUT
    sync_session.rollback()
    assert sync_session.scalar(show) == LOCK_TIMEOUT

    with sync_engine.connect() as connection:
        assert connection.scalar(show) != LOCK_TIMEOUT


async def test_session_does_not_wait_for_a_lock_for_ever(session: KwikAsyncSession, engine: AsyncEngine) -> None:
    """A row that `sync_session` holds makes a statement fail after five seconds, the application's included."""
    show = text("SHOW lock_timeout")
    assert await session.scalar(show) == LOCK_TIMEOUT
    await session.rollback()
    assert await session.scalar(show) == LOCK_TIMEOUT

    async with engine.connect() as connection:
        assert await connection.scalar(show) != LOCK_TIMEOUT


def test_sync_session_sees_the_seeded_users(
    sync_session: Session, settings: BaseKwikSettings, request: pytest.FixtureRequest
) -> None:
    """A test that asks only for the sync session has the users every database test has, also as a worker's first."""
    assert {"admin_user", "regular_user"} <= set(request.fixturenames)
    count = text("SELECT count(*) FROM users WHERE email = :email")
    assert sync_session.scalar(count, {"email": settings.FIRST_SUPERUSER}) == 1


def test_sync_engine_is_on_the_database_of_the_worker(sync_engine: Engine, engine: AsyncEngine) -> None:
    """The sync engine has the URL of the async one."""
    assert sync_engine.url == engine.sync_engine.url


def test_sync_engine_is_registered(sync_engine: Engine, engine_registry: object) -> None:
    """The engine is among those the worker knows, so that they can all be disposed."""
    assert sync_engine in engine_registry


async def test_sibling_session_shares_the_connection_of_the_test(
    sibling_session: AbstractAsyncContextManager[KwikAsyncSession],
    session: KwikAsyncSession,
    engine: AsyncEngine,
    admin_user: User,
) -> None:
    """It is another session that sees what the test flushed; its commit reaches the test and nothing else."""
    session.add(Role(name=ROLE_NAME, is_active=True, creator_user_id=admin_user.id))
    await session.flush()

    async with sibling_session as sibling:
        assert isinstance(sibling, type(session))
        assert sibling is not session
        assert await count_roles(sibling, ROLE_NAME) == ONE_ROLE
        sibling.add(Role(name=SIBLING_ROLE_NAME, is_active=True, creator_user_id=admin_user.id))
        await sibling.commit()
        sibling.add(Role(name=LOST_ROLE_NAME, is_active=True, creator_user_id=admin_user.id))
        await sibling.flush()

    # What the sibling did not commit is gone when its block ends.
    assert await count_roles(session, SIBLING_ROLE_NAME) == ONE_ROLE
    assert await count_roles(session, LOST_ROLE_NAME) == NO_ROLE
    assert await count_roles_outside(engine, SIBLING_ROLE_NAME) == NO_ROLE


async def test_each_test_begins_with_limiters_that_have_counted_nothing(bind: Bind, settings: BaseKwikSettings) -> None:
    """The application lasts for the whole run, and another test may have used up what is free."""

    async def send_nothing(_: PasswordReset) -> None:
        """Stand for the function that sends a link."""

    app = Kwik(
        settings=settings,
        api_router=api_router,
        login_limiter=InMemoryLoginLimiter(failures=1),
        send_password_reset=send_nothing,
    ).app
    form = {"username": "ada@example.com", "password": "a-wrong-password"}
    logins, requests = [], []
    for _ in range(2):
        async with bind(app) as client:
            logins += [(await client.post("/api/v1/login/access-token", data=form)).status_code for _ in range(2)]
            for _ in range(10):
                asked = await client.post("/api/v1/login/request-password-reset", json={"email": form["username"]})
                requests.append(asked.status_code)

    assert logins == [HTTPStatus.UNAUTHORIZED, HTTPStatus.TOO_MANY_REQUESTS] * 2
    assert set(requests) == {HTTPStatus.OK}
