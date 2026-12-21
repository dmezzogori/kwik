"""
Core pytest fixtures for Kwik testing.

These fixtures provide a public, reusable baseline to bootstrap a database-backed
testing environment for projects using Kwik. They are intentionally lightweight
and configurable via environment variables, so they work for both this repo and
external users without depending on the test suite internals.

Default behavior:
- `settings`: Builds `BaseKwikSettings` from environment variables (prefix `KWIK_`).
- `engine`: Creates a SQLAlchemy engine using `settings`, creates tables at session start,
  and drops them at the end of the test session.
- `postgres`: Starts a PostgreSQL container with Testcontainers.
- `session`: Provides a SQLAlchemy session per test whose work, commits included, is rolled back.
  It depends on the seeded users.
- `admin_user`/`regular_user`: Convenience users for common testing patterns.
- `admin_context`/`no_user_context`: Ready-to-use CRUD contexts.

None of them is autouse: the container, the schema and the users are created by the first test
that requests them.

Notes:
- External users can override any fixture in their own `conftest.py` to customize behavior
  (e.g., different DB lifecycle, seeded data, etc.).
- The default `settings` needs Testcontainers and Docker, through `postgres`. A project that uses a
  running PostgreSQL instead overrides `settings` so that `postgres` is never requested.
  See `kwik.settings.BaseKwikSettings`.

"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from testcontainers.community.postgres import PostgresContainer

from kwik.crud import Context, NoUserCtx, UserCtx, crud_users
from kwik.database import create_engine, create_session, session_scope
from kwik.models import Base
from kwik.schemas import UserRegistration
from kwik.settings import BaseKwikSettings
from kwik.testing._seed_sync import seed_admin_user
from kwik.testing.fixtures.transactions import rolled_back_session

if TYPE_CHECKING:
    from collections.abc import Generator

    from sqlalchemy.engine import Engine
    from sqlalchemy.orm import Session

    from kwik.models import User


@pytest.fixture(scope="session")
def postgres() -> Generator[PostgresContainer, None, None]:
    """Set up a PostgreSQL container for testing."""
    with PostgresContainer(
        "postgres:15-alpine",
        port=5432,
        username="postgres",
        password="root",  # noqa: S106
        dbname="kwik_test",
        driver="psycopg",
    ) as postgres:
        yield postgres


@pytest.fixture(scope="session")
def settings(postgres: PostgresContainer) -> BaseKwikSettings:
    """
    Create and return BaseKwikSettings configured for the test PostgreSQL container.

    Parameters
    ----------
    postgres : PostgresContainer
        The test PostgreSQL container instance.

    Returns
    -------
    BaseKwikSettings
        Settings object configured for the test database.

    """
    return BaseKwikSettings(
        POSTGRES_SERVER=postgres.get_container_host_ip(),
        POSTGRES_PORT=str(postgres.get_exposed_port(5432)),
        POSTGRES_DB="kwik_test",
        POSTGRES_USER="postgres",
        POSTGRES_PASSWORD="root",  # noqa: S106
    )


@pytest.fixture(scope="session")
def engine(settings: BaseKwikSettings) -> Generator[Engine, None, None]:
    """Create a database engine and manage schema lifecycle for tests."""
    engine = create_engine(settings)
    Base.metadata.create_all(bind=engine)
    try:
        yield engine
    finally:
        Base.metadata.drop_all(bind=engine)
        engine.dispose()


@pytest.fixture(scope="session")
def admin_user(settings: BaseKwikSettings, engine: Engine) -> User:
    """Create a shared admin user and ensure an admin role with permissions exists."""
    _session = create_session(engine=engine)
    with session_scope(session=_session, commit=True) as scoped_session:
        return seed_admin_user(session=scoped_session, settings=settings)


@pytest.fixture(scope="session")
def regular_user(engine: Engine) -> User:
    """Create a shared regular user for impersonation and auth tests."""
    _session = create_session(engine=engine)
    with session_scope(session=_session, commit=True) as scoped_session:
        regular_user = crud_users.create_if_not_exist(
            obj_in=UserRegistration(
                name="regular",
                surname="user",
                email="regular@example.com",
                password="regularpassword123",  # noqa: S106
                is_active=True,
            ),
            context=Context(session=scoped_session, user=None),
            filters={"email": "regular@example.com"},
        )
        _ = (regular_user.id, regular_user.name, regular_user.surname, regular_user.email)
        return regular_user


@pytest.fixture
def session(engine: Engine, admin_user: User, regular_user: User) -> Generator[Session, None, None]:  # noqa: ARG001
    """
    Yield a DB session whose work, commits included, is rolled back after the test.

    The seeded users are requested so every database test sees the same baseline, whichever
    fixtures it asks for and in whatever order the tests run on a worker.
    """
    with rolled_back_session(engine) as session:
        yield session


@pytest.fixture
def no_user_context(session: Session) -> NoUserCtx:
    """Context without user for non-privileged CRUD operations."""
    return Context(session=session, user=None)


@pytest.fixture
def admin_context(session: Session, admin_user: User) -> UserCtx:
    """Context with admin user for privileged CRUD operations."""
    return Context(session=session, user=admin_user)
