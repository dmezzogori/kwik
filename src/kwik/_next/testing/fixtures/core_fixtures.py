"""
Database fixtures of the kwik testing plugin.

- `postgres`: a PostgreSQL container, started with Testcontainers.
- `settings`: `BaseKwikSettings` for that container.
- `engine`: a pooled `AsyncEngine` over `settings`, disposed at the end of the test session.
- `kwik_schema`: creates the tables on `engine` and drops them at the end; override it to skip or change that.
- `admin_user`/`regular_user`: users seeded once, returned detached with their roles and the roles' permissions
  loaded.
- `session`: a `KwikAsyncSession` per test whose work, commits included, is rolled back.

None of them is autouse: the container, the schema and the users are created by the first test that requests them.
The default `settings` needs Testcontainers and Docker, through `postgres`; a project that uses a running PostgreSQL
overrides `settings` so that `postgres` is never requested.
"""

from __future__ import annotations

import weakref
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import select
from sqlalchemy.orm import selectinload
from testcontainers.community.postgres import PostgresContainer

from kwik._next.testing.fixtures.transactions import rolled_back_session
from kwik.crud import Context, crud_users
from kwik.database import async_session_scope, create_async_engine, create_async_session, on_engine_created
from kwik.models import Base, Role, User
from kwik.schemas import UserRegistration
from kwik.settings import BaseKwikSettings
from kwik.testing._seed_sync import seed_admin_user

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Generator

    from sqlalchemy.engine import Engine
    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
    from sqlalchemy.orm import Session

    from kwik.database import KwikAsyncSession

# The ports of the test databases the fixtures run against; test-side listeners act only on sessions bound to them.
_TEST_DATABASE_PORTS: set[int] = set()

_POSTGRES_IMAGE = "postgres:15-alpine"
_POSTGRES_PORT = 5432
_DATABASE = "kwik_test"
_USER = "postgres"
_PASSWORD = "root"  # noqa: S105 - the throwaway test container's password
_REGULAR_EMAIL = "regular@example.com"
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
    """Hold, weakly, every engine kwik creates on this worker from now on, and the `engine` fixture's value."""
    engines: weakref.WeakSet[Engine | AsyncEngine] = weakref.WeakSet()
    unregister = on_engine_created(engines.add)
    try:
        yield engines
    finally:
        unregister()


@pytest.fixture(scope="session")
async def engine(
    settings: BaseKwikSettings,
    engine_registry: weakref.WeakSet[Engine | AsyncEngine],
) -> AsyncGenerator[AsyncEngine, None]:
    """Return a pooled async engine for the test database, disposed at the end of the test session."""
    engine = create_async_engine(settings)
    # Added explicitly as well as through kwik's factory; a project that overrides `engine` must add its engine itself.
    engine_registry.add(engine)
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest.fixture(scope="session")
async def kwik_schema(engine: AsyncEngine) -> AsyncGenerator[None, None]:
    """Create kwik's tables on `engine` and drop them at the end of the test session."""
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    try:
        yield
    finally:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.drop_all)


def _seed_admin(session: Session, settings: BaseKwikSettings) -> int:
    """Seed the admin user and its role, and return the user's id."""
    return seed_admin_user(session=session, settings=settings).id


def _seed_regular(session: Session) -> int:
    """Seed the regular user, and return its id."""
    user = crud_users.create_if_not_exist(
        obj_in=UserRegistration(
            name="regular",
            surname="user",
            email=_REGULAR_EMAIL,
            password="regularpassword123",  # noqa: S106 - a test user's password
            is_active=True,
        ),
        context=Context(session=session, user=None),
        filters={"email": _REGULAR_EMAIL},
    )
    return user.id


async def _loaded_user(session: AsyncSession, user_id: int) -> User:
    """Load the user with its roles and their permissions, replacing whatever the session holds for it."""
    statement = (
        select(User)
        .where(User.id == user_id)
        .options(selectinload(User.roles).selectinload(Role.permissions))
        .execution_options(populate_existing=True)
    )
    return (await session.scalars(statement)).one()


@pytest.fixture(scope="session")
async def admin_user(
    settings: BaseKwikSettings,
    engine: AsyncEngine,
    kwik_schema: None,  # noqa: ARG001 - the tables
) -> User:
    """Seed the admin user, an admin role holding every permission, and their links; idempotent."""
    async with async_session_scope(session=create_async_session(engine), commit=True) as session:
        user_id = await session.run_sync(_seed_admin, settings)
        return await _loaded_user(session, user_id)


@pytest.fixture(scope="session")
async def regular_user(
    engine: AsyncEngine,
    kwik_schema: None,  # noqa: ARG001 - the tables
) -> User:
    """Seed a regular user without roles; idempotent."""
    async with async_session_scope(session=create_async_session(engine), commit=True) as session:
        user_id = await session.run_sync(_seed_regular)
        return await _loaded_user(session, user_id)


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
    """
    async with rolled_back_session(engine) as session:
        yield session
