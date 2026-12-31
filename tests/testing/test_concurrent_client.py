"""
Tests for the `concurrent_client` fixture: the database it makes, what it refuses, and what it leaves behind.

The behaviour of requests that run at the same time is pinned in `test_concurrency_problems.py`.
"""

import asyncio
import threading
from contextlib import contextmanager, nullcontext
from http import HTTPStatus
from typing import TYPE_CHECKING, NoReturn
from uuid import UUID, uuid4

import anyio
import pytest
from fastapi import APIRouter, Request
from sqlalchemy import create_engine, event, make_url, select, text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.pool import NullPool

from kwik.applications import Kwik
from kwik.database import create_async_engine, on_engine_created
from kwik.testing import IdentityAwareTestClient, leaks
from kwik.testing.fixtures import DEFAULT_ALLOWED_THREAD_PREFIXES, concurrent, rolled_back_session
from kwik.testing.fixtures.app_client import LifespanRegistry, bound_client
from kwik.testing.fixtures.concurrent import client_on_a_clone
from tests.app_models import User
from tests.shared import marker_name
from tests.testing.inner_run import INI, LIMIT_SECONDS
from tests.testing.role_app import (
    ACT_PATH,
    CALLER_PATH,
    HELD_PATH,
    IMPERSONATION_PATH,
    ROLES_PATH,
    count_roles,
    count_roles_outside,
    database_store,
    role_application,
)

if TYPE_CHECKING:
    import weakref
    from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
    from contextlib import AbstractAsyncContextManager

    import httpx2
    from fastapi import BackgroundTasks
    from sqlalchemy.engine import Engine
    from sqlalchemy.ext.asyncio import AsyncEngine

    from kwik.database import KwikAsyncSession
    from kwik.settings import BaseKwikSettings
    from kwik.testing.client import KwikClient

    type MakeDatabase = Callable[[str], Awaitable[str]]
    type OnAClone = Callable[..., AbstractAsyncContextManager[KwikClient]]
    type Leave = Callable[[AbstractAsyncContextManager[KwikClient]], Awaitable[None]]

ONE_ROLE = 1
NO_ROLE = 0
FAILURE = "failed on purpose"
APPLICATION_NAME = "kwik-test-holder"
LEFT_TASK = "left-by-the-test"
OWN_THREAD = "kwik-test-own"
OTHER_ADDRESS = ("sibling", 1)
SHORT_GRACE = 0.1
SHORT_WAIT = 0.02
POOL_SIZE = 3
# Longer than what a request that a test leaves behind takes, also on a loaded machine.
LONG_GRACE = 30.0
LATE_PATH = "/api/v1/late"
CREATE_DATABASE = "CREATE DATABASE"
DROP_DATABASE = "DROP DATABASE"
RUNNING_CREATE = text("SELECT count(*) FROM pg_stat_activity WHERE state = 'active' AND starts_with(query, :prefix)")
# PostgreSQL cuts longer names. A clone has eleven bytes after the name of its source.
NAME_BYTES = 63
# The workers share a server, on which each needs databases with names of its own.
OF_THE_WORKER = uuid4().hex
FULL_NAME = f"full_name_{OF_THE_WORKER}_".ljust(NAME_BYTES, "x")
LONGER_NAME = f"longer_name_{OF_THE_WORKER}_".ljust(NAME_BYTES + 7, "x")
# The two bytes of the first accented letter are the 52nd and the 53rd, where the name of the clone is cut.
ACCENTED_NAME = f"accented_name_{OF_THE_WORKER}_".ljust(51, "x") + 6 * "è"
FIXED_ID = UUID("0123456789abcdef0123456789abcdef")
FIXED_SUFFIX = "_c_01234567"
INNER_DATABASE_VARIABLE = "KWIK_POSTGRES_DB"


@pytest.fixture(scope="session")
def kwik_app(role_app: Kwik) -> Kwik:
    """Use the application with the role endpoints."""
    return role_app


@pytest.fixture
async def maintenance(settings: BaseKwikSettings) -> AsyncGenerator[AsyncEngine]:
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
) -> AsyncGenerator[LifespanRegistry]:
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

    def make(
        kwik: Kwik = kwik_app, *, allowed_thread_prefixes: tuple[str, ...] = DEFAULT_ALLOWED_THREAD_PREFIXES
    ) -> AbstractAsyncContextManager[KwikClient]:
        return client_on_a_clone(
            kwik,
            settings=settings,
            engines=engine_registry,
            lifespans=worker_lifespans if kwik is kwik_app else lifespans,
            allowed_thread_prefixes=allowed_thread_prefixes,
        )

    return make


@pytest.fixture
async def make_database(maintenance: AsyncEngine) -> AsyncGenerator[MakeDatabase]:
    """Return a function that creates a database and returns its name on the server; it is dropped after the test."""
    quoted = maintenance.dialect.identifier_preparer.quote_identifier
    made: list[str] = []

    async def make(name: str) -> str:
        async with maintenance.connect() as connection:
            await connection.exec_driver_sql(f"CREATE DATABASE {quoted(name)}")
            made.append(await connection.scalar(text("SELECT CAST(CAST(:name AS name) AS text)"), {"name": name}))
        return made[-1]

    yield make
    async with maintenance.connect() as connection:
        for name in made:
            await connection.exec_driver_sql(f"DROP DATABASE IF EXISTS {quoted(name)} WITH (FORCE)")


def settings_on(settings: BaseKwikSettings, database: str) -> BaseKwikSettings:
    """Return the settings with another database."""
    url = make_url(settings.SQLALCHEMY_DATABASE_URI).set(database=database)
    return settings.model_copy(update={"SQLALCHEMY_DATABASE_URI": url.render_as_string(hide_password=False)})


async def databases_of(maintenance: AsyncEngine) -> list[str]:
    """Return the names of all databases on the server."""
    async with maintenance.connect() as connection:
        return list(await connection.scalars(text("SELECT datname FROM pg_database")))


async def clones_of(maintenance: AsyncEngine, database: str) -> list[str]:
    """Return the names of the clones of `database` that exist."""
    return [name for name in await databases_of(maintenance) if name.startswith(f"{database}_c_")]


def database_of(client: KwikClient) -> str:
    """Return the name of the database the application's sessions are on."""
    return client.app.state.SessionLocal().bind.url.database


@contextmanager
def listening_to_statements_on_databases(
    maintenance: AsyncEngine, moment: str, listener: Callable[..., None]
) -> Generator[None]:
    """Call `listener` at the event `moment` of every engine that is created in the block for the server's database."""

    def listen(engine: Engine | AsyncEngine) -> None:
        if engine.url.database == maintenance.url.database:
            event.listen(engine.sync_engine, moment, listener)

    unregister = on_engine_created(listen)
    try:
        yield
    finally:
        unregister()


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


@pytest.mark.parametrize(
    ("fixture", "refused"), [("session", "session"), ("client", "session"), ("sync_session", "sync_session")]
)
def test_a_test_with_a_session_is_refused(request: pytest.FixtureRequest, fixture: str, refused: str) -> None:
    """A session of the test, also when another fixture requests it, has a connection to the database to be cloned."""
    request.getfixturevalue(fixture)

    with pytest.raises(pytest.fail.Exception, match=f"cannot be used with the {refused} fixture"):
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
    # Kept, so that no garbage collection closes the connections of the pool that the engine had until then.
    pool = engine.pool
    async with engine.connect() as connection:
        monkeypatch.setattr(concurrent, "_DISCONNECT_GRACE", SHORT_GRACE)
        await connection.execute(text(f"SET application_name = '{APPLICATION_NAME}'"))
        pid = await connection.scalar(text("SELECT pg_backend_pid()"))

        with pytest.raises(pytest.fail.Exception) as failure:
            async with on_a_clone():
                pytest.fail("the database was cloned")

    monkeypatch.undo()
    assert engine.pool is not pool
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


@pytest.mark.parametrize("statement", [CREATE_DATABASE, DROP_DATABASE])
@pytest.mark.parametrize("cancel", ["task", "scope"])
async def test_a_cancellation_while_the_clone_is_made_or_dropped_leaves_none(
    on_a_clone: OnAClone, maintenance: AsyncEngine, settings: BaseKwikSettings, cancel: str, statement: str
) -> None:
    """Both statements run to their end, and the cancellation of a task, as by Ctrl-C, is raised after that."""
    scope = anyio.CancelScope()

    async def use() -> None:
        with scope:
            async with on_a_clone():
                if statement == CREATE_DATABASE:
                    # A cancellation that was held back until the clone was made arrives here at the latest.
                    await anyio.sleep_forever()

    def cancel_twice(_connection: object, _cursor: object, sent: str, *_: object) -> None:
        if sent.startswith(statement):
            cancelled = scope if cancel == "scope" else using
            cancelled.cancel()
            asyncio.get_running_loop().call_later(SHORT_WAIT, cancelled.cancel)

    with listening_to_statements_on_databases(maintenance, "before_cursor_execute", cancel_twice):
        using = asyncio.create_task(use())
        await asyncio.wait({using})

    assert using.cancelled() is (cancel == "task")
    async with maintenance.connect() as connection:
        while await connection.scalar(RUNNING_CREATE, {"prefix": CREATE_DATABASE}):  # noqa: ASYNC110 - no event
            await asyncio.sleep(SHORT_GRACE)
    assert await clones_of(maintenance, settings.POSTGRES_DB) == []


async def test_an_error_that_is_not_the_answer_of_the_server_leaves_no_clone(
    on_a_clone: OnAClone, maintenance: AsyncEngine, settings: BaseKwikSettings
) -> None:
    """The server may have made the clone before a listener, for example, raises."""

    def fail(_connection: object, _cursor: object, sent: str, *_: object) -> None:
        if sent.startswith(CREATE_DATABASE):
            raise RuntimeError(FAILURE)

    with (
        listening_to_statements_on_databases(maintenance, "after_cursor_execute", fail),
        pytest.raises(RuntimeError, match=FAILURE),
    ):
        async with on_a_clone():
            pytest.fail("the error did not come out")

    assert await clones_of(maintenance, settings.POSTGRES_DB) == []


async def test_what_client_refuses_while_a_request_runs_is_allowed(
    concurrent_client: KwikClient, admin_user: User, regular_user: User
) -> None:
    """Requests of the client, of a sibling and as a user are sent, and the test uses sessions of the application."""
    before, after = marker_name(), marker_name()
    state = concurrent_client.app.state
    role = (await concurrent_client.post(ROLES_PATH, params={"name": before, "creator_id": admin_user.id})).json()
    arrived, state.release = asyncio.Event(), asyncio.Event()
    state.reached = arrived.set
    running = asyncio.create_task(concurrent_client.put(f"{HELD_PATH}/{role['id']}", params={"name": after}))
    async with asyncio.timeout(LONG_GRACE):
        await arrived.wait()

    sibling = concurrent_client.sibling(client_address=OTHER_ADDRESS)
    for client in (concurrent_client, sibling):
        assert (await client.get(ROLES_PATH, params={"name": after})).json() == {"count": ONE_ROLE}
        caller = await IdentityAwareTestClient(client).get_as(regular_user, CALLER_PATH)
        assert caller.json()["user_id"] == regular_user.id
    async with state.SessionLocal.begin() as session:
        assert await count_roles(session, after) == ONE_ROLE

    assert not running.done()
    state.release.set()
    assert (await running).status_code == HTTPStatus.OK


async def test_an_endpoint_can_send_overlapping_requests_with_new_tokens(
    on_a_clone: OnAClone, settings: BaseKwikSettings, admin_user: User, regular_user: User
) -> None:
    """Also with a store on a database session: the token is not written in the transaction of the running request."""
    ids = [admin_user.id, regular_user.id]
    responses: list[httpx2.Response] = []

    async with on_a_clone(role_application(settings, auth_session_store_factory=database_store)) as client:
        users = IdentityAwareTestClient(client)

        async def act(_background: BackgroundTasks) -> None:
            requests = (users.get_as(user, CALLER_PATH) for user in (admin_user, regular_user))
            responses.extend(await asyncio.gather(*requests))

        client.app.state.act = act
        await client.post(ACT_PATH)

    assert [response.json()["user_id"] for response in responses] == ids


async def test_an_impersonation_with_a_store_on_the_database(
    on_a_clone: OnAClone, settings: BaseKwikSettings, admin_user: User, regular_user: User
) -> None:
    """Both sessions are committed, that of the impersonator and that of the user."""
    async with on_a_clone(role_application(settings, auth_session_store_factory=database_store)) as client:
        users = IdentityAwareTestClient(client)
        response = await users.get_as(regular_user, IMPERSONATION_PATH, impersonator=admin_user)

    assert response.json() == {"user_id": regular_user.id, "impersonator": str(admin_user.id)}


@pytest.mark.parametrize("ending", ["passed", "failed", "cancelled"])
async def test_a_request_left_running_stays_on_the_clone(
    on_a_clone: OnAClone, settings: BaseKwikSettings, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    """A session that the application opens after the test is not on the database of the worker."""
    monkeypatch.setattr(leaks, "_LEAK_GRACE", LONG_GRACE)
    databases: list[str] = []
    arrived = asyncio.Event()
    router = APIRouter()

    @router.get("/late")
    async def open_a_session_late(request: Request) -> None:
        arrived.set()
        await asyncio.sleep(SHORT_WAIT)
        async with request.app.state.SessionLocal() as session:
            databases.append(await session.scalar(text("SELECT CAST(current_database() AS text)")))

    failure = pytest.raises(RuntimeError, match=FAILURE) if ending == "failed" else nullcontext()
    with failure, anyio.CancelScope() as scope:
        async with on_a_clone(Kwik(settings=settings, api_router=router)) as client:
            clone = database_of(client)
            left = asyncio.create_task(client.get(LATE_PATH))
            await arrived.wait()
            if ending == "failed":
                raise RuntimeError(FAILURE)
            if ending == "cancelled":
                scope.cancel()
                await anyio.sleep_forever()

    await asyncio.wait({left})
    assert databases == [clone]


@pytest.mark.parametrize("name", [FULL_NAME, LONGER_NAME, ACCENTED_NAME], ids=["full", "longer", "accented"])
async def test_a_long_name_is_cut_before_the_suffix_of_the_clone(
    make_database: MakeDatabase, maintenance: AsyncEngine, settings: BaseKwikSettings, name: str
) -> None:
    """The clone has a name of its own that PostgreSQL does not cut, so that the source is not dropped in its place."""
    source = await make_database(name)
    on_source = settings_on(settings, name)

    async with concurrent._cloned_database(on_source, []) as clone:
        assert clone != source
        assert len(clone.encode()) <= NAME_BYTES
        engine = create_async_engine(on_source, poolclass=NullPool, database=clone)
        async with engine.connect() as connection:
            assert await connection.scalar(text("SELECT CAST(current_database() AS text)")) == clone

    left = await databases_of(maintenance)
    assert source in left
    assert clone not in left


async def test_an_open_connection_to_a_database_with_a_long_name_is_named(
    make_database: MakeDatabase, settings: BaseKwikSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The server knows the database by the cut name, and lists the connections to it under that."""
    await make_database(LONGER_NAME)
    on_source = settings_on(settings, LONGER_NAME)
    monkeypatch.setattr(concurrent, "_DISCONNECT_GRACE", SHORT_GRACE)

    async with create_async_engine(on_source, poolclass=NullPool).connect() as connection:
        pid = await connection.scalar(text("SELECT pg_backend_pid()"))
        with pytest.raises(pytest.fail.Exception, match=f"pid {pid}"):
            async with concurrent._cloned_database(on_source, []):
                pytest.fail("the database was cloned")


async def test_a_database_that_the_fixture_did_not_make_is_not_dropped(
    on_a_clone: OnAClone,
    make_database: MakeDatabase,
    maintenance: AsyncEngine,
    settings: BaseKwikSettings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the server refuses to make the clone, a database that has its name belongs to somebody else."""
    monkeypatch.setattr(concurrent, "uuid4", lambda: FIXED_ID)
    foreign = await make_database(f"{settings.POSTGRES_DB}{FIXED_SUFFIX}")

    with pytest.raises(ProgrammingError, match="already exists"):
        async with on_a_clone():
            pytest.fail("the database was cloned")

    assert foreign in await databases_of(maintenance)


def test_a_clone_never_has_the_name_of_its_source(monkeypatch: pytest.MonkeyPatch) -> None:
    """The one name for which that would happen is refused."""
    monkeypatch.setattr(concurrent, "uuid4", lambda: FIXED_ID)
    source = FULL_NAME[: -len(FIXED_SUFFIX)] + FIXED_SUFFIX

    with pytest.raises(RuntimeError, match=source):
        concurrent._clone_name(source)


async def test_engines_are_known_by_the_name_of_their_database() -> None:
    """The host and the port may be written in more than one way, and a name that PostgreSQL cuts at two lengths."""
    urls = ("//host/", "//host:5432/", "//127.0.0.1:5432/")
    engines = [create_engine(f"postgresql+psycopg:{url}{LONGER_NAME}") for url in urls]
    engines.append(create_engine(f"postgresql+psycopg://host/{LONGER_NAME[:NAME_BYTES]}"))
    others = [create_engine("postgresql+psycopg://host/another"), create_engine("postgresql+psycopg://host")]
    disposed: list[Engine] = []
    for engine in (*engines, *others):
        event.listen(engine, "engine_disposed", disposed.append)

    async with concurrent._no_idle_connections([*engines, *others], LONGER_NAME[:NAME_BYTES]):
        assert disposed == engines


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


async def test_the_lifespan_may_leave_the_threads_that_the_test_allows(
    on_a_clone: OnAClone, lifespans: LifespanRegistry, settings: BaseKwikSettings
) -> None:
    """The prefixes hold for the end of the lifespan too, when only this fixture uses the application."""
    release = threading.Event()
    thread = threading.Thread(name=OWN_THREAD, target=release.wait)

    async def seed(_session: KwikAsyncSession, _settings: BaseKwikSettings) -> None:
        thread.start()

    kwik = role_application(settings, seed_db=seed)
    try:
        async with on_a_clone(kwik, allowed_thread_prefixes=(*DEFAULT_ALLOWED_THREAD_PREFIXES, OWN_THREAD)):
            pass

        await lifespans.stop_all()
    finally:
        release.set()
        thread.join()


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
    # The connections that came back wait in the pools for the next use, still open.
    assert (engine.pool.checkedin(), sync_engine.pool.checkedin()) == (1, 1)
    backends = []
    for _ in range(2):
        async with engine.connect() as connection:
            backends.append(await connection.scalar(text("SELECT pg_backend_pid()")))
    assert backends[0] == backends[1]


# A project of its own whose first test uses the fixture: nothing but the fixture creates the tables and the users. Its
# engine is one that kwik makes before `engine_registry` listens.
INNER_CONFTEST = """
import pytest

from kwik.database import create_async_engine
from kwik.models.plain import ApiKey, Permission, Role, User
from kwik.settings import BaseKwikSettings

pytest_plugins = ("kwik.testing.fixtures",)


@pytest.fixture(scope="session")
def settings() -> BaseKwikSettings:
    return BaseKwikSettings()


@pytest.fixture(scope="session")
async def engine(settings):
    engine = create_async_engine(settings)
    yield engine
    await engine.dispose()
"""
IN_ORDER = """
import asyncio

from sqlalchemy import func, select

from kwik.testing import IdentityAwareTestClient
from kwik.models.plain import Role, User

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

    async def test_example_of_the_docstring(self, concurrent_client, admin_user):
        async with concurrent_client.app.state.SessionLocal.begin() as session:
            session.add(Role(name="reader", is_active=True, creator_user_id=admin_user.id))
        users = IdentityAwareTestClient(concurrent_client)

        responses = await asyncio.gather(*(users.get_as(admin_user, "/api/v1/roles/") for _ in range(2)))

        assert [response.status_code for response in responses] == [200, 200]
        assert "reader" in responses[0].text

    async def test_that_fails(self, concurrent_client, kwik_app, admin_user):
        await add_role(kwik_app.app.state.SessionLocal, admin_user)
        raise AssertionError("failed on purpose")
"""

# A request that a test leaves behind opens a session of its own when the test is over.
LATE_REQUESTS = """
import asyncio

import pytest
from fastapi import APIRouter, Request
from sqlalchemy import func, select

from kwik.applications import Kwik
from kwik.testing import leaks
from kwik.models.plain import Role

leaks._LEAK_GRACE = 30.0
NAME = "kwik-test-late"
arrivals = []
databases = []
requests = []
router = APIRouter()


@router.post("/late")
async def write_late(creator_id: int, request: Request) -> None:
    arrivals.append(creator_id)
    await asyncio.sleep(0.02)
    async with request.app.state.SessionLocal.begin() as session:
        databases.append(session.bind.url.database)
        session.add(Role(name=NAME, is_active=True, creator_user_id=creator_id))


@pytest.fixture(scope="session")
def kwik_app(settings):
    return Kwik(settings=settings, api_router=router)


async def leave_a_request(client, admin_user):
    before = len(arrivals)
    requests.append(asyncio.create_task(client.post("/api/v1/late", params={"creator_id": admin_user.id})))
    while len(arrivals) == before:
        await asyncio.sleep(0)


class TestLateRequests:
    async def test_that_passes(self, concurrent_client, admin_user):
        await leave_a_request(concurrent_client, admin_user)

    async def test_that_fails(self, concurrent_client, admin_user):
        await leave_a_request(concurrent_client, admin_user)
        raise AssertionError("failed on purpose")

    async def test_that_sees_nothing_of_them(self, session, settings):
        assert [request.result().status_code for request in requests] == [200, 200]
        assert settings.POSTGRES_DB not in databases
        assert await session.scalar(select(func.count()).select_from(Role).where(Role.name == NAME)) == 0
"""
# Requested later, a session is refused when the test is over.
LATER_SESSIONS = """
import pytest


@pytest.mark.parametrize("fixture", ["session", "client", "sync_session"])
def test_with_a_later_session(request, concurrent_client, fixture):
    request.getfixturevalue(fixture)
"""


@pytest.fixture
async def inner_database(
    maintenance: AsyncEngine, settings: BaseKwikSettings, monkeypatch: pytest.MonkeyPatch
) -> AsyncGenerator[str]:
    """Create an empty database for a pytest run in a process of its own, and point kwik's settings there at it."""
    url = make_url(settings.SQLALCHEMY_DATABASE_URI)
    name = f"kwik_test_inner_{uuid4().hex}"
    monkeypatch.delenv("KWIK_SQLALCHEMY_DATABASE_URI", raising=False)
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
    """
    The first test of a project may use the fixture, and the engine and the application work for the next ones.

    Those see nothing of a request that a test left behind. A session that a test requests later fails it at its end.
    """
    pytester.makeini(INI)
    pytester.makeconftest(INNER_CONFTEST)
    pytester.makepyfile(test_1_in_order=IN_ORDER, test_2_late=LATE_REQUESTS, test_3_later=LATER_SESSIONS)

    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", timeout=LIMIT_SECONDS)

    result.assert_outcomes(passed=9, failed=2, errors=3)
    result.stdout.fnmatch_lines_random(
        [
            "*ERROR at teardown of test_with_a_later_session?session?*",
            "concurrent_client cannot be used with the session fixture*",
            "*ERROR at teardown of test_with_a_later_session?client?*",
            "*ERROR at teardown of test_with_a_later_session?sync_session?*",
            "concurrent_client cannot be used with the sync_session fixture*",
        ]
    )

    async def remaining_clones() -> list[str]:
        engine = create_async_engine(settings, poolclass=NullPool, database="postgres")
        return await clones_of(engine, inner_database)

    assert asyncio.run(remaining_clones()) == []
