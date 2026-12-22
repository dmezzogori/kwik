"""
Tests for the `concurrent_client` fixture: the database it makes, what it refuses, and what it leaves behind.

The behaviour of requests that run at the same time is pinned in `tests/_next/test_concurrency_problems.py`.
"""

from __future__ import annotations

import asyncio
from http import HTTPStatus
from typing import TYPE_CHECKING, NoReturn
from uuid import uuid4

import anyio
import pytest
from sqlalchemy import event, make_url, select, text
from sqlalchemy.pool import NullPool

from kwik._next.testing.fixtures import DEFAULT_ALLOWED_THREAD_PREFIXES, concurrent, rolled_back_session
from kwik._next.testing.fixtures.app_client import LifespanRegistry, bound_client
from kwik._next.testing.fixtures.concurrent import client_on_a_clone
from kwik.database import create_async_engine, on_engine_created
from kwik.models import User
from tests._next.testing.inner_run import INI
from tests._next.testing.role_app import ROLES_PATH, count_roles_outside, role_application
from tests.shared import marker_name

if TYPE_CHECKING:
    import weakref
    from collections.abc import AsyncGenerator, Awaitable, Callable
    from contextlib import AbstractAsyncContextManager

    from sqlalchemy.engine import Engine
    from sqlalchemy.ext.asyncio import AsyncEngine

    from kwik._next.applications import Kwik
    from kwik._next.testing.client import KwikClient
    from kwik.database import KwikAsyncSession
    from kwik.settings import BaseKwikSettings

    type OnAClone = Callable[..., AbstractAsyncContextManager[KwikClient]]
    type Leave = Callable[[AbstractAsyncContextManager[KwikClient]], Awaitable[None]]

ONE_ROLE = 1
NO_ROLE = 0
FAILURE = "failed on purpose"
APPLICATION_NAME = "kwik-test-holder"
LEFT_TASK = "left-by-the-test"
SHORT_GRACE = 0.1
POOL_SIZE = 3
CREATE_DATABASE = "CREATE DATABASE"
RUNNING_CREATE = text("SELECT count(*) FROM pg_stat_activity WHERE state = 'active' AND starts_with(query, :prefix)")
INNER_DATABASE_VARIABLE = "KWIK_POSTGRES_DB"


@pytest.fixture(scope="session")
def kwik_app(role_app: Kwik) -> Kwik:
    """Use the application with the role endpoints."""
    return role_app


@pytest.fixture
async def maintenance(settings: BaseKwikSettings) -> AsyncGenerator[AsyncEngine, None]:
    """Return an engine on the server's own database, for statements on databases."""
    engine = create_async_engine(settings, poolclass=NullPool, database="postgres")
    yield engine.execution_options(isolation_level="AUTOCOMMIT")
    await engine.dispose()


@pytest.fixture
def worker_lifespans(_kwik_lifespans: LifespanRegistry) -> LifespanRegistry:
    """Return the registry that has the lifespan of `kwik_app`, which must not be started twice."""
    return _kwik_lifespans


@pytest.fixture
async def lifespans(
    kwik_schema: None,  # noqa: ARG001 - the tables
) -> AsyncGenerator[LifespanRegistry, None]:
    """Return an empty registry for the application a test makes, stopped after the test."""
    registry = LifespanRegistry()
    yield registry
    await registry.stop_all()


@pytest.fixture
def on_a_clone(  # noqa: PLR0913, PLR0917 - fixtures
    kwik_app: Kwik,
    settings: BaseKwikSettings,
    engine_registry: weakref.WeakSet[Engine | AsyncEngine],
    worker_lifespans: LifespanRegistry,
    lifespans: LifespanRegistry,
    admin_user: User,  # noqa: ARG001 - the baseline
) -> OnAClone:
    """Return a function that makes the client of the fixture, of `kwik_app` or another application."""

    def make(kwik: Kwik = kwik_app) -> AbstractAsyncContextManager[KwikClient]:
        return client_on_a_clone(
            kwik,
            settings=settings,
            engines=engine_registry,
            lifespans=worker_lifespans if kwik is kwik_app else lifespans,
            allowed_thread_prefixes=DEFAULT_ALLOWED_THREAD_PREFIXES,
        )

    return make


async def clones_of(maintenance: AsyncEngine, database: str) -> list[str]:
    """Return the names of the clones of `database` that exist."""
    statement = text("SELECT datname FROM pg_database WHERE starts_with(datname, :prefix)")
    async with maintenance.connect() as connection:
        return list(await connection.scalars(statement, {"prefix": f"{database}_c_"}))


def database_of(client: KwikClient) -> str:
    """Return the name of the database the application's sessions are on."""
    return client.app.state.SessionLocal().bind.url.database


async def test_the_application_commits_on_a_clone_with_the_data_of_the_worker(
    concurrent_client: KwikClient, settings: BaseKwikSettings, engine: AsyncEngine, admin_user: User
) -> None:
    """The clone has the seeded users; what a request writes is committed there, and only there."""
    name = marker_name()
    clone = concurrent_client.app.state.SessionLocal().bind
    assert clone.url.database.startswith(f"{settings.POSTGRES_DB}_c_")
    async with clone.connect() as connection:
        assert await connection.scalar(select(User.id).where(User.email == admin_user.email)) == admin_user.id

    response = await concurrent_client.post(ROLES_PATH, params={"name": name, "creator_id": admin_user.id})

    assert response.status_code == HTTPStatus.OK
    assert await count_roles_outside(clone, name) == ONE_ROLE
    assert await count_roles_outside(engine, name) == NO_ROLE


@pytest.mark.parametrize("fixture", ["session", "client"])
def test_a_test_with_a_session_is_refused(request: pytest.FixtureRequest, fixture: str) -> None:
    """The test's session, also when another fixture requests it, has a connection to the database to be cloned."""
    request.getfixturevalue(fixture)

    with pytest.raises(pytest.fail.Exception, match="cannot be used with the session fixture"):
        request.getfixturevalue("concurrent_client")


async def test_an_open_connection_is_named(
    on_a_clone: OnAClone,
    engine: AsyncEngine,
    maintenance: AsyncEngine,
    settings: BaseKwikSettings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A connection that is still checked out after the engines were disposed of fails the test, which says whose.

    It is closed when it comes back, so that the next test can clone the database.
    """
    async with engine.connect() as connection:
        monkeypatch.setattr(concurrent, "_DISCONNECT_GRACE", SHORT_GRACE)
        await connection.execute(text(f"SET application_name = '{APPLICATION_NAME}'"))
        pid = await connection.scalar(text("SELECT pg_backend_pid()"))

        with pytest.raises(pytest.fail.Exception) as failure:
            async with on_a_clone():
                pytest.fail("the database was cloned")

    monkeypatch.undo()
    message = str(failure.value)
    assert f"pid {pid}, application '{APPLICATION_NAME}', idle in transaction" in message
    assert "SELECT pg_backend_pid()" in message
    assert await clones_of(maintenance, settings.POSTGRES_DB) == []
    async with on_a_clone():
        assert len(await clones_of(maintenance, settings.POSTGRES_DB)) == 1


async def leave_by_failure(block: AbstractAsyncContextManager[KwikClient]) -> None:
    """Fail inside the block."""
    with pytest.raises(RuntimeError, match=FAILURE):
        async with block:
            raise RuntimeError(FAILURE)


async def leave_by_cancelled_task(block: AbstractAsyncContextManager[KwikClient]) -> None:
    """Cancel the task that is inside the block."""
    entered = asyncio.Event()

    async def stay() -> None:
        async with block:
            entered.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(stay())
    await asyncio.wait({task, waiting := asyncio.create_task(entered.wait())}, return_when=asyncio.FIRST_COMPLETED)
    waiting.cancel()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def leave_by_cancelled_scope(block: AbstractAsyncContextManager[KwikClient]) -> None:
    """Cancel the AnyIO scope around the block, in which every later `await` that is not shielded is cancelled."""
    with anyio.CancelScope() as scope:
        async with block:
            scope.cancel()
            await anyio.sleep_forever()
    assert scope.cancelled_caught


async def leave_a_task_running(block: AbstractAsyncContextManager[KwikClient]) -> None:
    """Leave a task running at the end of the block, which fails the test as it does with `client`."""
    with pytest.raises(pytest.fail.Exception, match=LEFT_TASK):
        async with block:
            task = asyncio.create_task(asyncio.Event().wait(), name=LEFT_TASK)
    assert task.cancelled()


@pytest.mark.parametrize(
    "leave", [leave_by_failure, leave_by_cancelled_task, leave_by_cancelled_scope, leave_a_task_running]
)
async def test_the_clone_is_dropped_however_the_test_ends(
    on_a_clone: OnAClone, maintenance: AsyncEngine, settings: BaseKwikSettings, kwik_app: Kwik, leave: Leave
) -> None:
    """No clone stays, also with a connection of the application open, and its session factory comes back."""
    await leave(on_a_clone())

    assert await clones_of(maintenance, settings.POSTGRES_DB) == []
    assert kwik_app.app.state.SessionLocal().bind.url.database == settings.POSTGRES_DB


@pytest.mark.parametrize("cancel", ["task", "scope"])
async def test_a_cancellation_while_the_clone_is_made_leaves_none(
    on_a_clone: OnAClone, maintenance: AsyncEngine, settings: BaseKwikSettings, cancel: str
) -> None:
    """The server goes on with a statement whose client is gone, so the clone must not be made after it was dropped."""

    def cancel_the_statement(_connection: object, _cursor: object, statement: str, *_: object) -> None:
        if statement.startswith(CREATE_DATABASE):
            (scope if cancel == "scope" else asyncio.current_task()).cancel()

    def listen(engine: Engine | AsyncEngine) -> None:
        if engine.url.database == maintenance.url.database:
            event.listen(engine.sync_engine, "before_cursor_execute", cancel_the_statement)

    async def enter() -> None:
        async with on_a_clone():
            # A cancellation that was held back until the clone was made arrives here.
            await anyio.sleep_forever()

    unregister = on_engine_created(listen)
    try:
        with anyio.CancelScope() as scope:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.create_task(enter()) if cancel == "task" else await enter()
    finally:
        unregister()

    async with maintenance.connect() as connection:
        while await connection.scalar(RUNNING_CREATE, {"prefix": CREATE_DATABASE}):  # noqa: ASYNC110 - no event
            await asyncio.sleep(SHORT_GRACE)
    assert await clones_of(maintenance, settings.POSTGRES_DB) == []


async def test_a_connection_of_the_test_does_not_keep_the_clone(
    on_a_clone: OnAClone, maintenance: AsyncEngine, settings: BaseKwikSettings
) -> None:
    """The clone is dropped although the test left one of its connections open."""
    async with on_a_clone() as client:
        clone = client.app.state.SessionLocal().bind
        connection = await clone.connect()
        await connection.execute(text("SELECT 1"))
        assert await clones_of(maintenance, settings.POSTGRES_DB) == [database_of(client)]

    assert await clones_of(maintenance, settings.POSTGRES_DB) == []
    await connection.invalidate()
    await connection.close()


async def test_an_application_that_does_not_start_leaves_no_clone(
    on_a_clone: OnAClone, maintenance: AsyncEngine, settings: BaseKwikSettings
) -> None:
    """The error of the start-up comes out."""

    async def seed(_session: KwikAsyncSession, _settings: BaseKwikSettings) -> NoReturn:
        raise RuntimeError(FAILURE)

    with pytest.raises(RuntimeError, match=FAILURE):
        async with on_a_clone(role_application(settings, seed_db=seed)):
            pytest.fail("the application started")

    assert await clones_of(maintenance, settings.POSTGRES_DB) == []


async def test_the_pool_has_the_settings_of_the_application(on_a_clone: OnAClone, settings: BaseKwikSettings) -> None:
    """An application with a small pool has a small pool here too."""
    small = role_application(settings.model_copy(update={"POSTGRES_POOL_SIZE": POOL_SIZE}))

    async with on_a_clone(small) as client:
        assert client.app.state.SessionLocal().bind.pool.size() == POOL_SIZE


async def test_the_worker_goes_on_with_its_own_database(  # noqa: PLR0913, PLR0917 - fixtures
    on_a_clone: OnAClone,
    engine: AsyncEngine,
    sync_engine: Engine,
    kwik_app: Kwik,
    worker_lifespans: LifespanRegistry,
    admin_user: User,
) -> None:
    """The engines and the application, whose idle connections were closed for the clone, connect again after it."""
    name = marker_name()
    parameters = {"name": name, "creator_id": admin_user.id}
    with sync_engine.connect() as connection:
        assert connection.scalar(text("SELECT 1")) == 1
    async with on_a_clone() as client:
        assert (await client.post(ROLES_PATH, params=parameters)).status_code == HTTPStatus.OK

    async with (
        rolled_back_session(engine) as session,
        bound_client(
            kwik_app.app, session, lifespans=worker_lifespans, allowed_thread_prefixes=DEFAULT_ALLOWED_THREAD_PREFIXES
        ) as client,
    ):
        assert (await client.get(ROLES_PATH, params={"name": name})).json() == {"count": NO_ROLE}
        assert (await client.post(ROLES_PATH, params=parameters)).status_code == HTTPStatus.OK
        assert (await client.get(ROLES_PATH, params={"name": name})).json() == {"count": ONE_ROLE}
    with sync_engine.connect() as connection:
        assert connection.scalar(text("SELECT 1")) == 1
    # The connections that came back wait in the pools for the next use.
    assert (engine.pool.checkedin(), sync_engine.pool.checkedin()) == (1, 1)


# A project of its own whose first test uses the fixture: nothing but the fixture creates the tables and the users.
INNER_CONFTEST = """
import pytest

from kwik.settings import BaseKwikSettings

pytest_plugins = ("kwik._next.testing.fixtures",)


@pytest.fixture(scope="session")
def settings() -> BaseKwikSettings:
    return BaseKwikSettings()
"""
INNER_TESTS = """
from sqlalchemy import func, select

from kwik.models import Role, User

NAME = "kwik-test-inner"


async def count(factory, name=NAME):
    async with factory() as session:
        return await session.scalar(select(func.count()).select_from(Role).where(Role.name == name))


async def add_role(factory, admin_user):
    async with factory.begin() as session:
        session.add(Role(name=NAME, is_active=True, creator_user_id=admin_user.id))


class TestInOrder:
    async def test_first_on_a_clone(self, concurrent_client, kwik_app, admin_user):
        factory = kwik_app.app.state.SessionLocal
        await add_role(factory, admin_user)
        assert await count(factory) == 1
        response = await concurrent_client.get("/api/v1/users/me")
        assert response.status_code == 401

    async def test_then_on_the_database_of_the_worker(self, client, session, kwik_app, admin_user):
        assert await session.scalar(select(func.count()).select_from(User)) == 2
        assert await count(kwik_app.app.state.SessionLocal) == 0
        login = {"username": admin_user.email, "password": "admin"}
        assert (await client.post("/api/v1/login/access-token", data=login)).status_code == 200

    async def test_then_on_another_clone(self, concurrent_client, kwik_app, admin_user):
        factory = kwik_app.app.state.SessionLocal
        assert await count(factory) == 0
        await add_role(factory, admin_user)

    async def test_that_fails(self, concurrent_client, kwik_app, admin_user):
        await add_role(kwik_app.app.state.SessionLocal, admin_user)
        raise AssertionError("failed on purpose")
"""


@pytest.fixture
async def inner_database(
    maintenance: AsyncEngine, settings: BaseKwikSettings, monkeypatch: pytest.MonkeyPatch
) -> AsyncGenerator[str, None]:
    """Create an empty database for a pytest run in a process of its own, and point kwik's settings there at it."""
    url = make_url(settings.SQLALCHEMY_DATABASE_URI)
    name = f"kwik_test_inner_{uuid4().hex}"
    monkeypatch.setenv(INNER_DATABASE_VARIABLE, name)
    monkeypatch.setenv("KWIK_POSTGRES_SERVER", str(url.host))
    monkeypatch.setenv("KWIK_POSTGRES_PORT", str(url.port))
    monkeypatch.setenv("KWIK_POSTGRES_USER", str(url.username))
    monkeypatch.setenv("KWIK_POSTGRES_PASSWORD", str(url.password))
    async with maintenance.connect() as connection:
        await connection.execute(text(f"CREATE DATABASE {name}"))
    yield name
    async with maintenance.connect() as connection:
        await connection.execute(text(f"DROP DATABASE {name} WITH (FORCE)"))


def test_tests_that_follow_each_other_in_one_process(
    pytester: pytest.Pytester,
    inner_database: str,
    settings: BaseKwikSettings,
) -> None:
    """The first test of a project may use the fixture, and the engine and the application work for the next ones."""
    pytester.makeini(INI)
    pytester.makeconftest(INNER_CONFTEST)
    pytester.makepyfile(INNER_TESTS)

    result = pytester.runpytest_subprocess("-p", "no:cacheprovider")

    result.assert_outcomes(passed=3, failed=1)

    async def remaining_clones() -> list[str]:
        engine = create_async_engine(settings, poolclass=NullPool, database="postgres")
        return await clones_of(engine, inner_database)

    assert asyncio.run(remaining_clones()) == []
