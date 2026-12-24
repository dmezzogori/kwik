"""
Tests for the database fixtures of the 2.0 testing plugin.

Each test's work is rolled back, commits included; an application bound to the test's session sees its data; the
seeded users exist and come back with their roles and permissions loaded; and a relationship of kwik's models that a
query did not load raises when it is read.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from fastapi import FastAPI
from sqlalchemy import func, inspect, select
from sqlalchemy.exc import InvalidRequestError

from kwik.core.enum import Permissions
from kwik.database import KwikAsyncSession, create_async_engine
from kwik.models import Role, User
from kwik.testing.fixtures import bind_app_sessions, core_fixtures, rolled_back_session, seed_admin_user
from tests.support import admin_id
from tests.testing.inner_run import LIMIT_SECONDS

if TYPE_CHECKING:
    from weakref import WeakSet

    from sqlalchemy.engine import Engine
    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

    from kwik.settings import BaseKwikSettings

# A role each isolation test commits; the test that runs second on a worker must not find it.
ISOLATION_ROLE = "kwik-test-isolation"
BOUND_ROLE = "kwik-test-bound-factory"
APP_ROLE = "kwik-test-app-session"
ADMIN_EMAIL = "admin@example.com"
ENVIRONMENT_SUPERUSER = "someone-else@example.com"
DATABASE_PORT = 5432
CONTAINER_DATABASE = f"postgresql+psycopg://postgres:root@localhost:{DATABASE_PORT}/kwik_test"
ENVIRONMENT_DATABASE = "postgresql+psycopg://someone:secret@db.example.com:5432/environment"
FIXTURES_PAGE = Path(__file__).parents[2] / "docs" / "handbook" / "docs" / "testing-fixtures.md"
EXAMPLE_HEADING = "### Use an existing database"


async def count_roles(session: AsyncSession, name: str) -> int:
    """Return how many roles named `name` the session sees."""
    return await session.scalar(select(func.count()).select_from(Role).where(Role.name == name)) or 0


@pytest.mark.parametrize("run", ["first", "second"])
async def test_committed_work_does_not_reach_the_next_test(
    session: KwikAsyncSession,
    admin_user: User,
    run: str,  # noqa: ARG001 - runs the same test twice
) -> None:
    """A role committed by one test is gone in the next: its commit only released a savepoint."""
    assert await count_roles(session, ISOLATION_ROLE) == 0

    session.add(Role(name=ISOLATION_ROLE, is_active=True, creator_user_id=admin_user.id))
    await session.commit()

    assert await count_roles(session, ISOLATION_ROLE) == 1


async def test_rolled_back_session_discards_commits(
    engine: AsyncEngine,
    kwik_schema: None,  # noqa: ARG001 - the tables
    admin_user: User,
) -> None:
    """Work committed in one rolled-back session is gone in the next one."""
    async with rolled_back_session(engine) as session:
        assert isinstance(session, KwikAsyncSession)
        assert session.info["kwik_connection"] is session.bind
        session.add(Role(name=ISOLATION_ROLE, is_active=True, creator_user_id=admin_user.id))
        await session.commit()
        assert await count_roles(session, ISOLATION_ROLE) == 1

    async with rolled_back_session(engine) as session:
        assert await count_roles(session, ISOLATION_ROLE) == 0


async def test_bound_factory_sees_the_test_data(session: KwikAsyncSession, admin_user: User) -> None:
    """Sessions of the bound factory share the test's connection, and the previous factory comes back afterwards."""
    app = FastAPI()
    previous = object()
    app.state.SessionLocal = previous
    session.add(Role(name=BOUND_ROLE, is_active=True, creator_user_id=admin_user.id))
    await session.flush()

    async with bind_app_sessions(app, session):
        assert app.dependency_overrides == {}
        async with app.state.SessionLocal() as app_session:
            assert isinstance(app_session, KwikAsyncSession)
            assert await count_roles(app_session, BOUND_ROLE) == 1
            app_session.add(Role(name=APP_ROLE, is_active=True, creator_user_id=admin_user.id))
            await app_session.commit()

    assert app.state.SessionLocal is previous
    assert await count_roles(session, APP_ROLE) == 1


async def test_bind_app_sessions_restores_a_missing_factory(session: KwikAsyncSession) -> None:
    """An application without a session factory has none again after the block."""
    app = FastAPI()

    async with bind_app_sessions(app, session):
        assert hasattr(app.state, "SessionLocal")

    assert not hasattr(app.state, "SessionLocal")


async def test_seeded_users(session: KwikAsyncSession, admin_user: User, regular_user: User) -> None:
    """The seeded users exist, come back detached, and the admin's permissions read without a query."""
    assert await admin_id(session) == admin_user.id
    assert await session.get(User, regular_user.id) is not None
    assert inspect(admin_user).detached
    assert inspect(regular_user).detached
    assert {permission.name for permission in admin_user.permissions} == {member.value for member in Permissions}
    assert regular_user.roles == []


async def test_seed_admin_user_returns_the_existing_admin(
    session: KwikAsyncSession, settings: BaseKwikSettings, admin_user: User
) -> None:
    """Seeding again adds no user: it returns the seeded admin, with its roles and permissions loaded."""
    users_before = await session.scalar(select(func.count(User.id)))

    seeded = await seed_admin_user(session=session, settings=settings)

    assert seeded.id == admin_user.id
    assert await session.scalar(select(func.count(User.id))) == users_before
    assert {permission.name for permission in seeded.permissions} == {member.value for member in Permissions}


async def test_a_relationship_that_the_query_did_not_load_raises(session: KwikAsyncSession) -> None:
    """The mapping of kwik's models says so, and the fixtures leave it as it is."""
    user = (await session.scalars(select(User))).first()
    assert user is not None

    with pytest.raises(InvalidRequestError, match="lazy='raise'"):
        _ = user.roles


def test_engine_registry_holds_the_engine(
    engine: AsyncEngine,
    engine_registry: WeakSet[Engine | AsyncEngine],
) -> None:
    """The engine fixture's engine is in the registry of the engines created on this worker."""
    assert engine in engine_registry


async def test_engine_registry_holds_every_engine_kwik_creates(
    settings: BaseKwikSettings,
    engine_registry: WeakSet[Engine | AsyncEngine],
) -> None:
    """An engine created through kwik's factory enters the registry, whoever creates it."""
    created = create_async_engine(settings)
    try:
        assert created in engine_registry
    finally:
        await created.dispose()


def test_settings_fixture_ignores_the_environment_superuser(monkeypatch: pytest.MonkeyPatch) -> None:
    """The seeded admin's email does not depend on the environment, so `admin_id` always finds it."""
    monkeypatch.setenv("KWIK_FIRST_SUPERUSER", ENVIRONMENT_SUPERUSER)
    container = SimpleNamespace(get_exposed_port=lambda _port: DATABASE_PORT, get_container_host_ip=lambda: "localhost")

    configured = core_fixtures.settings.__wrapped__(container)

    assert configured.FIRST_SUPERUSER == ADMIN_EMAIL


def test_settings_fixture_ignores_a_database_of_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """The tests, which drop the tables at the end, stay on the container when a URI is set for the application."""
    monkeypatch.setenv("KWIK_SQLALCHEMY_DATABASE_URI", ENVIRONMENT_DATABASE)
    container = SimpleNamespace(get_exposed_port=lambda _port: DATABASE_PORT, get_container_host_ip=lambda: "localhost")

    configured = core_fixtures.settings.__wrapped__(container)

    assert configured.SQLALCHEMY_DATABASE_URI == CONTAINER_DATABASE


def test_the_example_of_the_handbook_ignores_a_database_of_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """So does the `settings` that the handbook shows for a database that exists."""
    monkeypatch.setenv("KWIK_SQLALCHEMY_DATABASE_URI", ENVIRONMENT_DATABASE)
    section = FIXTURES_PAGE.read_text(encoding="utf-8").partition(EXAMPLE_HEADING)[2]
    names: dict[str, Any] = {}
    exec(section.partition("```python\n")[2].partition("```")[0], names)  # noqa: S102 - the example of the handbook

    configured = names["settings"].__wrapped__()

    assert configured.SQLALCHEMY_DATABASE_URI == "postgresql+psycopg://postgres:root@127.0.0.1:5432/kwik_test"


async def test_bind_app_sessions_rejects_a_session_not_made_by_rolled_back_session(engine: AsyncEngine) -> None:
    """A plain session has no test connection to join; the error names the helper that makes one."""
    app = FastAPI()

    async with KwikAsyncSession(bind=engine) as plain:
        with pytest.raises(ValueError, match="rolled_back_session"):
            async with bind_app_sessions(app, plain):
                pytest.fail("the block must not run")

    assert not hasattr(app.state, "SessionLocal")


# The first test is interrupted as by pytest-timeout: the exception leaves the loop, and the body of the test waits on.
TASKS_LEFT_BEHIND = """
import asyncio
import signal

import pytest

go_on = asyncio.Event()
went_on = []
tasks = []


async def test_interrupted(session):
    signal.signal(signal.SIGALRM, lambda *_: pytest.fail("interrupted"))
    signal.setitimer(signal.ITIMER_REAL, 0.05)
    await go_on.wait()
    went_on.append("the body")


async def test_passed(session):
    tasks.append(asyncio.create_task(go_on.wait(), name="left-by-passed"))


async def test_the_next_one(session):
    assert tasks[0].cancelled()
    go_on.set()
    await asyncio.sleep(0.01)
    assert went_on == []


async def test_that_ends_its_tasks(session):
    tasks.append(asyncio.create_task(asyncio.sleep(0)))
"""


def test_a_test_with_a_session_leaves_no_task_running(inner_project: pytest.Pytester) -> None:
    """A task that a test, or its interrupted body, leaves would go on in the next tests: it is named and cancelled."""
    inner_project.makepyfile(TASKS_LEFT_BEHIND)

    result = inner_project.runpytest_subprocess("-p", "no:cacheprovider", timeout=LIMIT_SECONDS)

    result.assert_outcomes(passed=3, failed=1, errors=2)
    result.stdout.fnmatch_lines(["*still pending:*(test_interrupted)*", "*still pending:*left-by-passed*"])
