"""
Database fixtures of the kwik testing plugin.

- `postgres`: a PostgreSQL container, started with Testcontainers.
- `settings`: `BaseKwikSettings` for that container.
- `engine`: a pooled `AsyncEngine` over `settings`, disposed at the end of the test session.
- `kwik_schema`: creates the tables on `engine` and drops them at the end; override it to skip or change that.
- `admin_user`/`regular_user`: users seeded once, returned detached with their roles and the roles' permissions
  loaded.
- `session`: a `KwikAsyncSession` per test whose work, commits included, is rolled back.
- `no_user_context`/`admin_context`: CRUD contexts over `session`, without a user and with `admin_user`.

None of them is autouse: the container, the schema and the users are created by the first test that requests them.
`_kwik_shared_users` is, and does nothing for a test without the users.
The default `settings` needs Testcontainers and Docker, through `postgres`; a project that uses a running PostgreSQL
overrides `settings` so that `postgres` is never requested.
"""

from __future__ import annotations

import weakref
from typing import TYPE_CHECKING

import anyio
import pytest
from psycopg.errors import LockNotAvailable
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from testcontainers.community.postgres import PostgresContainer

from kwik._next.crud import Context
from kwik._next.testing.fixtures.transactions import LOCK_TIMEOUT, rolled_back_session
from kwik._next.testing.leaks import TaskCheck
from kwik._next.testing.open_connections import describe_connections, open_connections
from kwik._next.testing.seed import seed_admin_user, seed_regular_user
from kwik._next.testing.shared_users import put_back
from kwik.database import async_session_scope, create_async_engine, create_async_session, on_engine_created
from kwik.models import Base
from kwik.settings import BaseKwikSettings

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Generator

    from sqlalchemy.engine import Engine
    from sqlalchemy.ext.asyncio import AsyncEngine

    from kwik._next.crud import NoUserCtx, UserCtx
    from kwik.database import KwikAsyncSession
    from kwik.models import User

# The ports of the test databases the fixtures run against; test-side listeners act only on sessions bound to them.
_TEST_DATABASE_PORTS: set[int] = set()

_POSTGRES_IMAGE = "postgres:15-alpine"
_POSTGRES_PORT = 5432
_DATABASE = "kwik_test"
_USER = "postgres"
_PASSWORD = "root"  # noqa: S105 - the throwaway test container's password
_REGULAR_EMAIL = "regular@example.com"
# The fixtures whose users all tests of a worker share.
_SHARED_USERS = ("admin_user", "regular_user")
# The seeded admin's email, passed to the settings explicitly so the environment cannot change it.
_ADMIN_EMAIL = BaseKwikSettings.model_fields["FIRST_SUPERUSER"].default


@pytest.fixture(scope="session")
def postgres() -> Generator[PostgresContainer, None, None]:
    """Start a PostgreSQL container for the test session."""
    with PostgresContainer(_POSTGRES_IMAGE, driver="psycopg", dbname=_DATABASE, username=_USER, password=_PASSWORD) as (
        container
    ):
        yield container


@pytest.fixture(scope="session")
def settings(postgres: PostgresContainer) -> BaseKwikSettings:
    """Return settings for the test container, and mark its port as a test database's."""
    port = postgres.get_exposed_port(_POSTGRES_PORT)
    _TEST_DATABASE_PORTS.add(int(port))
    return BaseKwikSettings(
        POSTGRES_SERVER=postgres.get_container_host_ip(),
        POSTGRES_PORT=str(port),
        POSTGRES_DB=_DATABASE,
        POSTGRES_USER=_USER,
        POSTGRES_PASSWORD=_PASSWORD,
        FIRST_SUPERUSER=_ADMIN_EMAIL,
    )


@pytest.fixture(scope="session")
def engine_registry() -> Generator[weakref.WeakSet[Engine | AsyncEngine], None, None]:
    """Hold, weakly, every engine that kwik creates on this worker from now on, and what a fixture adds."""
    engines: weakref.WeakSet[Engine | AsyncEngine] = weakref.WeakSet()
    unregister = on_engine_created(engines.add)
    try:
        yield engines
    finally:
        unregister()


@pytest.fixture(scope="session")
async def engine(
    settings: BaseKwikSettings,
    engine_registry: weakref.WeakSet[Engine | AsyncEngine],  # noqa: ARG001 - kwik's factory adds the engine to it
) -> AsyncGenerator[AsyncEngine, None]:
    """Return a pooled async engine for the test database, disposed at the end of the test session."""
    engine = create_async_engine(settings)
    try:
        yield engine
    finally:
        await engine.dispose()


async def _drop_tables(engine: AsyncEngine) -> None:
    """Drop the tables, or fail within a few seconds, naming the connections with a transaction that may use one."""
    try:
        async with engine.begin() as connection:
            await connection.execute(LOCK_TIMEOUT)
            await connection.run_sync(Base.metadata.drop_all)
    except OperationalError as error:
        if not isinstance(error.orig, LockNotAvailable):
            raise
    else:
        return
    async with engine.connect() as connection:
        database = await connection.scalar(text("SELECT CAST(current_database() AS text)"))
        rows = [row for row in await open_connections(connection, database) if row.state != "idle"]
    pytest.fail(
        "the test session cannot drop the tables, which connections still use. A test, or a fixture, has left them "
        f"in a transaction, and has to close what it opens:\n{describe_connections(rows)}",
        pytrace=False,
    )


@pytest.fixture(scope="session")
async def kwik_schema(engine: AsyncEngine) -> AsyncGenerator[None, None]:
    """Create kwik's tables on `engine` and drop them at the end of the test session."""
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    try:
        yield
    finally:
        await _drop_tables(engine)


@pytest.fixture(scope="session")
async def admin_user(
    settings: BaseKwikSettings,
    engine: AsyncEngine,
    kwik_schema: None,  # noqa: ARG001 - the tables
) -> User:
    """Seed the admin user, an admin role holding every permission, and their links; idempotent."""
    async with async_session_scope(session=create_async_session(engine), commit=True) as session:
        return await seed_admin_user(session=session, settings=settings)


@pytest.fixture(scope="session")
async def regular_user(
    engine: AsyncEngine,
    kwik_schema: None,  # noqa: ARG001 - the tables
) -> User:
    """Seed a regular user without roles; idempotent."""
    async with async_session_scope(session=create_async_session(engine), commit=True) as session:
        return await seed_regular_user(session=session, email=_REGULAR_EMAIL)


@pytest.fixture(autouse=True)
def _kwik_shared_users(request: pytest.FixtureRequest) -> Generator[None, None, None]:
    """
    Put `admin_user` and `regular_user`, and their roles, back to what they were when the test began.

    Pytest sets up the fixtures of the wider scopes first, so what this one finds are the users that tests share. An
    override that makes a user for each test comes later, and needs no putting back.
    """
    values = getattr(request.node, "funcargs", {})
    with put_back([values[name] for name in _SHARED_USERS if name in values]):
        yield


@pytest.fixture
async def session(
    engine: AsyncEngine,
    kwik_schema: None,  # noqa: ARG001 - the tables
    admin_user: User,  # noqa: ARG001 - the baseline
    regular_user: User,  # noqa: ARG001 - the baseline
) -> AsyncGenerator[KwikAsyncSession, None]:
    """
    Yield a session whose work, commits included, is rolled back after the test.

    The seeded users are requested so every database test sees the same baseline, whichever fixtures it asks for and
    in whatever order the tests run on a worker.

    The application's sessions share its connection. When this session is in a transaction, which its first statement
    or flush begins, what a request commits is inside it, and `rollback` undoes that too.

    The test fails if it leaves asyncio tasks running, such as its own body after a timeout; they are cancelled.
    """
    async with rolled_back_session(engine) as session:
        tasks = TaskCheck()
        try:
            yield session
        finally:
            # While the connection is there: what a task still does on it is rolled back with the test.
            with anyio.CancelScope(shield=True):
                problems = await tasks.problems()
    if problems:
        pytest.fail("\n".join(problems), pytrace=False)


@pytest.fixture
def no_user_context(session: KwikAsyncSession) -> NoUserCtx:
    """Context without user for non-privileged CRUD operations."""
    return Context(session=session, user=None)


@pytest.fixture
def admin_context(session: KwikAsyncSession, admin_user: User) -> UserCtx:
    """Context with admin user for privileged CRUD operations."""
    return Context(session=session, user=admin_user)
