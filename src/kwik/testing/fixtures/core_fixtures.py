"""
Database fixtures of the kwik testing plugin.

- `postgres`: a PostgreSQL container, started with Testcontainers, or with `kwik_shared_postgres` the database of the
  worker on a server that all workers of pytest-xdist share.
- `settings`: `BaseKwikSettings` for that container.
- `engine`: a pooled `AsyncEngine` over `settings`, disposed at the end of the test session.
- `kwik_schema`: creates the tables on `engine` and drops them at the end; override it to skip or change that. In a
  database that has one of them already it creates and drops nothing, and stops the run.
- `kwik_user_columns`: values for the columns of the application, for the users of the tests; none by default.
- `admin_user`/`regular_user`: users seeded once, returned detached with their roles and the roles' permissions
  loaded. In an application without kwik's tables each is a `MissingUser`, which raises when a test uses it.
- `session`: a `KwikAsyncSession` per test whose work, commits included, is rolled back.
- `no_user_context`/`admin_context`: CRUD contexts over `session`, without a user and with `admin_user`.

None of them is autouse: the container, the schema and the users are created by the first test that requests them.
`_kwik_shared_users` and `_kwik_columns_for_scenarios` are, and do nothing for a test without the users or the values.
The default `settings` needs Testcontainers and Docker, through `postgres`; a project that uses a running PostgreSQL
overrides `settings` so that `postgres` is never requested.
"""

import weakref
from typing import TYPE_CHECKING, cast

import anyio
import pytest
from psycopg.errors import LockNotAvailable
from sqlalchemy import Sequence, func, inspect, select, text
from sqlalchemy.dialects.postgresql import NamedType
from sqlalchemy.exc import OperationalError
from sqlalchemy.types import SchemaType

from kwik.crud import Context
from kwik.database import async_session_scope, create_async_engine, create_async_session, on_engine_created
from kwik.models import Base
from kwik.models._registry import has_models
from kwik.settings import BaseKwikSettings
from kwik.testing._missing_users import MissingUser, raise_missing
from kwik.testing.fixtures.transactions import LOCK_TIMEOUT, rolled_back_session
from kwik.testing.leaks import TaskCheck
from kwik.testing.open_connections import describe_connections, open_connections
from kwik.testing.scenario import columns_of_the_test
from kwik.testing.seed import seed_admin_user, seed_regular_user
from kwik.testing.shared_server import DATABASE, PASSWORD, POSTGRES_PORT, USER, new_container, worker_database
from kwik.testing.shared_users import put_back

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Generator, Mapping

    from sqlalchemy import Connection, Table
    from sqlalchemy.engine import Engine
    from sqlalchemy.ext.asyncio import AsyncEngine
    from testcontainers.community.postgres import PostgresContainer

    from kwik.crud import NoUserCtx, UserCtx
    from kwik.database import KwikAsyncSession
    from kwik.models import UserColumns
    from kwik.testing.shared_server import SharedPostgres

_REGULAR_EMAIL = "regular@example.com"
# The fixtures whose users all tests of a worker share.
_SHARED_USERS = ("admin_user", "regular_user")
# The key of the advisory lock that a worker holds while it looks for the tables and creates them.
_SCHEMA_LOCK = int.from_bytes(b"kwiktest")
_NAMES_IN_MESSAGE = 5
# The seeded admin's email, passed to the settings explicitly so the environment cannot change it.
_ADMIN_EMAIL = BaseKwikSettings.model_fields["FIRST_SUPERUSER"].default


@pytest.fixture(scope="session")
def postgres(pytestconfig: pytest.Config) -> Generator[PostgresContainer | SharedPostgres]:
    """Start a PostgreSQL container for the test session, or make a database on the one that the workers share."""
    shared = worker_database(pytestconfig)
    if shared is not None:
        yield shared
        return
    with new_container(pytestconfig) as container:
        yield container


@pytest.fixture(scope="session")
def settings(postgres: PostgresContainer | SharedPostgres) -> BaseKwikSettings:
    """Return settings for the test database; its errors show the parameters of the statement."""
    return BaseKwikSettings(
        POSTGRES_SERVER=postgres.get_container_host_ip(),
        POSTGRES_PORT=str(postgres.get_exposed_port(POSTGRES_PORT)),
        # An override of `postgres` may have nothing but the two methods.
        POSTGRES_DB=getattr(postgres, "dbname", DATABASE),
        POSTGRES_USER=USER,
        POSTGRES_PASSWORD=PASSWORD,
        POSTGRES_HIDE_PARAMETERS=False,
        FIRST_SUPERUSER=_ADMIN_EMAIL,
    )


@pytest.fixture(scope="session")
def engine_registry() -> Generator[weakref.WeakSet[Engine | AsyncEngine]]:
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
) -> AsyncGenerator[AsyncEngine]:
    """Return a pooled async engine for the test database, disposed at the end of the test session."""
    engine = create_async_engine(settings)
    try:
        yield engine
    finally:
        await engine.dispose()


def _existing_names(connection: Connection) -> dict[str, list[str]]:
    """
    Return the tables, types and sequences of the models that the database has already, by kind.

    They are those that `create_all` leaves out because they exist, and that `drop_all` drops all the same.
    """
    metadata, inspector = Base.metadata, inspect(connection)
    # A type can be in a schema that no table is in.
    schemas = {None, *metadata.schemas, *inspector.get_schema_names()}
    types = [
        declared.dialect_impl(connection.dialect)
        for schema in schemas
        for declared in metadata.get_schema_objects(SchemaType, schema=schema)
    ]
    sequences = [one for schema in schemas for one in metadata.get_schema_objects(Sequence, schema=schema)]
    kinds = {
        "tables": (metadata.tables.values(), inspector.has_table),
        # An enum can be a column of text, and `create_type=False` leaves the type to the application.
        "types": ([one for one in types if isinstance(one, NamedType) and one.create_type], inspector.has_type),
        "sequences": ([one for one in sequences if not one.optional], inspector.has_sequence),
    }
    existing = {
        kind: sorted(
            {
                f"{one.schema}.{one.name}" if one.schema else str(one.name)
                for one in wanted
                if exists(one.name, schema=connection.schema_for_object(one))
            }
        )
        for kind, (wanted, exists) in kinds.items()
    }
    return {kind: names for kind, names in existing.items() if names}


def _create_tables(connection: Connection) -> str | None:
    """
    Create the tables of the models, unless the database has one of them; then create none, and return what to do.

    The same goes for their types and sequences. Of several workers on one database, the first one creates the tables,
    and the others wait and then find them.
    """
    connection.execute(select(func.pg_advisory_xact_lock(_SCHEMA_LOCK)))
    existing = _existing_names(connection)
    if not existing:
        Base.metadata.create_all(connection)
        return None
    # Where the connection really leads, since a URI can leave out what libpq reads from the environment.
    server = connection.connection.driver_connection.info
    found = "; ".join(
        f"{kind} {', '.join(names[:_NAMES_IN_MESSAGE])}"
        + (f" and {len(names) - _NAMES_IN_MESSAGE} more" if len(names) > _NAMES_IN_MESSAGE else "")
        for kind, names in existing.items()
    )
    return (
        f"the database `{server.dbname}` on {server.host}:{server.port} already has {found}.\n"
        "The run stops here, and nothing was changed: `kwik_schema` drops the tables at the end of a run, with their "
        "types and sequences, and never what it has not created.\n"
        "- Give the fixture `settings` an empty database that is only for tests.\n"
        "- If an interrupted run has left them there, drop them.\n"
        "- With several workers of pytest-xdist, give each a database of its own.\n"
        "- If your own code creates the tables, as with migrations, do that in an override of `kwik_schema`, in the "
        "`conftest.py` at the top, so that all tests with the database have it."
    )


async def _drop_tables(engine: AsyncEngine, tables: list[Table]) -> None:
    """Drop the tables, or fail within a few seconds, naming the connections with a transaction that may use one."""
    try:
        async with engine.begin() as connection:
            await connection.execute(LOCK_TIMEOUT)
            await connection.run_sync(Base.metadata.drop_all, tables=tables)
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
async def kwik_schema(request: pytest.FixtureRequest, engine: AsyncEngine) -> AsyncGenerator[None]:
    """
    Create kwik's tables on `engine` and drop them at the end of the test session.

    When the database already has one of them, or one of their types or sequences, the run stops, and the database is
    left as it is.
    """
    async with engine.begin() as connection:
        refusal = await connection.run_sync(_create_tables)
    if refusal:
        # Not `pytest.exit`: pytest-xdist does not show its text.
        request.session.shouldfail = "the database of the tests is not empty"
        pytest.fail(refusal, pytrace=False)
    created = list(Base.metadata.tables.values())
    try:
        yield
    finally:
        await _drop_tables(engine, created)


@pytest.fixture(scope="session")
def kwik_user_columns() -> Mapping[str, object]:
    """
    Return the values for the columns that the application has added to its users, for those of the tests: none.

    Override it, in the root conftest, where a column needs a value. `admin_user`, `regular_user`, `user_factory` and
    `Scenario` take them.
    """
    return {}


@pytest.fixture(scope="session")
async def admin_user(
    settings: BaseKwikSettings,
    engine: AsyncEngine,
    kwik_schema: None,  # noqa: ARG001 - the tables
    kwik_user_columns: Mapping[str, object],
) -> UserColumns:
    """Seed the admin user, an admin role holding every permission, and their links; idempotent."""
    if not has_models():
        return cast("UserColumns", MissingUser("admin_user"))
    async with async_session_scope(session=create_async_session(engine), commit=True) as session:
        return await seed_admin_user(session=session, settings=settings, columns=kwik_user_columns)


@pytest.fixture(scope="session")
async def regular_user(
    engine: AsyncEngine,
    kwik_schema: None,  # noqa: ARG001 - the tables
    kwik_user_columns: Mapping[str, object],
) -> UserColumns:
    """Seed a regular user without roles; idempotent."""
    if not has_models():
        return cast("UserColumns", MissingUser("regular_user"))
    async with async_session_scope(session=create_async_session(engine), commit=True) as session:
        return await seed_regular_user(session=session, email=_REGULAR_EMAIL, columns=kwik_user_columns)


@pytest.fixture(autouse=True)
def _kwik_shared_users(request: pytest.FixtureRequest) -> Generator[None]:
    """
    Put `admin_user` and `regular_user`, and their roles, back to what they were when the test began.

    Pytest sets up the fixtures of the wider scopes first, so what this one finds are the users that tests share. An
    override that makes a user for each test comes later, and needs no putting back.
    """
    values = getattr(request.node, "funcargs", {})
    with put_back([values[name] for name in _SHARED_USERS if name in values]):
        yield


@pytest.fixture(autouse=True)
def _kwik_columns_for_scenarios(request: pytest.FixtureRequest) -> Generator[None]:
    """
    Give a `Scenario` that the test builds the value of `kwik_user_columns`, which it cannot request.

    Only when the fixture was set up for the test anyway: one of an application may need the database.
    """
    values = getattr(request.node, "funcargs", {})
    with columns_of_the_test(values.get("kwik_user_columns", {})):
        yield


@pytest.fixture
async def session(
    engine: AsyncEngine,
    kwik_schema: None,  # noqa: ARG001 - the tables
    admin_user: UserColumns,  # noqa: ARG001 - the baseline
    regular_user: UserColumns,  # noqa: ARG001 - the baseline
    kwik_user_columns: Mapping[str, object],  # noqa: ARG001 - for a `Scenario`, also when the users are overridden
) -> AsyncGenerator[KwikAsyncSession]:
    """
    Yield a session whose work, commits included, is rolled back after the test.

    The seeded users are requested so every database test sees the same baseline, whichever fixtures it asks for and
    in whatever order the tests run on a worker. An application without kwik's tables has none, unless it overrides
    them.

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
def admin_context(session: KwikAsyncSession, admin_user: UserColumns) -> UserCtx:
    """Context with admin user for privileged CRUD operations."""
    if isinstance(admin_user, MissingUser):
        raise_missing("admin_context")
    return Context(session=session, user=admin_user)
