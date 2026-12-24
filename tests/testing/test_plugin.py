"""Tests for the kwik pytest plugin's fixture wiring: the database starts only for tests that use it."""

from __future__ import annotations

import asyncio
import tomllib
from importlib import import_module
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import create_async_engine

from kwik.core.enum import Permissions
from kwik.crud import Context, crud_permissions, crud_users
from kwik.models import Permission
from kwik.schemas import PermissionDefinition
from kwik.testing.fixtures import seed_admin_user
from kwik.testing.seed import load_user
from tests.testing.inner_run import INI, LIMIT_SECONDS

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from pytest import Pytester  # noqa: PT013
    from sqlalchemy.ext.asyncio import AsyncEngine

    from kwik.crud import NoUserCtx
    from kwik.database import KwikAsyncSession
    from kwik.models import User
    from kwik.settings import BaseKwikSettings

REGULAR_USER_EMAIL = "regular@example.com"
API_TABLE = ("tools", "kwik-migrate", "src", "kwik_migrate", "data", "kwik_2_0.toml")
# The packages whose public names the API table lists.
PUBLIC_PACKAGES = ("kwik.testing", "kwik.testing.fixtures")

# Loads the plugin and makes any test that reaches for the container fail loudly.
NO_CONTAINER_CONFTEST = '''
import pytest

pytest_plugins = ("kwik.testing.fixtures",)


@pytest.fixture(scope="session")
def postgres() -> None:
    """Fail if anything starts the plugin's container."""
    pytest.fail("postgres started")
'''


def test_test_without_db_fixtures_starts_no_container(pytester: Pytester) -> None:
    """A test that requests no database fixture never starts PostgreSQL."""
    pytester.makeini(INI)
    pytester.makeconftest(NO_CONTAINER_CONFTEST)
    pytester.makepyfile(
        """
        def test_x():
            pass
        """,
    )

    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", timeout=LIMIT_SECONDS)

    result.assert_outcomes(passed=1)


async def test_session_sees_both_seeded_users(session: KwikAsyncSession, settings: BaseKwikSettings) -> None:
    """Requesting only ``session`` is enough to find the admin and the regular user."""
    context = Context(session=session, user=None)

    assert await crud_users.get_by_email(email=settings.FIRST_SUPERUSER, context=context) is not None
    assert await crud_users.get_by_email(email=REGULAR_USER_EMAIL, context=context) is not None


async def test_admin_user_fixture_reports_every_permission(admin_user: User, no_user_context: NoUserCtx) -> None:
    """The fixture object itself, not reloaded through a session, carries the admin's permissions."""
    every_permission = [permission.value for permission in Permissions]
    assert {permission.name for permission in admin_user.permissions} == set(every_permission)
    assert await crud_users.has_permissions(user=admin_user, permissions=every_permission, context=no_user_context)


async def test_seed_admin_user_returns_the_existing_admin(
    session: KwikAsyncSession, settings: BaseKwikSettings, admin_user: User
) -> None:
    """Seeding again finds the admin the fixture created instead of creating another one."""
    assert (await seed_admin_user(session=session, settings=settings)).id == admin_user.id


async def test_admin_user_holds_every_permission(session: KwikAsyncSession, admin_user: User) -> None:
    """The seeded admin reaches every permission, and the rows carry the audit columns ``create`` sets."""
    admin = await load_user(session, admin_user.id)
    reachable = {permission.name for role in admin.roles for permission in role.permissions}
    assert reachable == {permission.value for permission in Permissions}

    seeded = list(await session.scalars(select(Permission).where(Permission.name.in_(reachable))))
    reference = await crud_permissions.create(
        obj_in=PermissionDefinition(name="reference.permission"),
        context=Context(session=session, user=admin),
    )
    for permission in seeded:
        assert permission.creator_user_id == reference.creator_user_id == admin.id
        assert permission.last_modifier_user_id == reference.last_modifier_user_id
        assert permission.last_modification_time == reference.last_modification_time
        assert permission.creation_time is not None


@pytest.fixture
async def pytester_database(engine: AsyncEngine) -> AsyncGenerator[str, None]:
    """
    Create an empty database in this worker's container for one pytester run.

    The run creates and drops its own schema, so it must not share the database this suite uses.
    """
    name = f"kwik_pytester_{uuid4().hex}"
    autocommit = engine.execution_options(isolation_level="AUTOCOMMIT")
    async with autocommit.connect() as connection:
        await connection.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        yield name
    finally:
        async with autocommit.connect() as connection:
            await connection.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))


def _database_conftest(settings: BaseKwikSettings, database: str) -> str:
    """Load the plugin with ``settings`` pointing at ``database`` in this worker's container."""
    return f"""
import pytest

from kwik.settings import BaseKwikSettings

pytest_plugins = ("kwik.testing.fixtures",)


@pytest.fixture(scope="session")
def settings() -> BaseKwikSettings:
    return BaseKwikSettings(
        POSTGRES_SERVER={settings.POSTGRES_SERVER!r},
        POSTGRES_PORT={settings.POSTGRES_PORT!r},
        POSTGRES_USER={settings.POSTGRES_USER!r},
        POSTGRES_PASSWORD={settings.POSTGRES_PASSWORD!r},
        POSTGRES_DB={database!r},
    )
"""


# The shutdown writes too: the tables must still exist when the lifespan stops, at the end of the test session.
SEEDING_APP_CONFTEST = """
from contextlib import asynccontextmanager

import pytest
from fastapi import APIRouter

from kwik.applications import Kwik
from kwik.crud import Context, crud_users
from kwik.database import async_session_scope
from kwik.schemas import UserRegistration


async def _add_user(session, name):
    await crud_users.create_if_not_exist(
        obj_in=UserRegistration(
            name=name, surname="user", email=f"{name}@example.com", password="seededpassword123"
        ),
        context=Context(session=session, user=None),
        filters={"email": f"{name}@example.com"},
    )


async def _seed(session, settings):
    await _add_user(session, "seeded")


@pytest.fixture(scope="session")
def kwik_app(settings):
    kwik = Kwik(settings=settings, api_router=APIRouter(), seed_db=_seed)
    lifespan = kwik.app.router.lifespan_context

    @asynccontextmanager
    async def writing_at_shutdown(app):
        async with lifespan(app):
            yield
            async with async_session_scope(session=app.state.SessionLocal(), commit=True) as session:
                await _add_user(session, "last")

    kwik.app.router.lifespan_context = writing_at_shutdown
    return kwik
"""


def test_client_starts_a_seeding_app_after_the_schema(
    pytester: Pytester, settings: BaseKwikSettings, pytester_database: str
) -> None:
    """A ``kwik_app`` whose lifespan writes to the database works with ``client`` as the worker's first test."""
    pytester.makeini(INI)
    pytester.makeconftest(_database_conftest(settings, pytester_database) + SEEDING_APP_CONFTEST)
    pytester.makepyfile(
        """
        from kwik.crud import Context, crud_users


        # The lifespans are requested first: they stop before the tables are dropped wherever a test names them.
        async def test_seeded_user_visible(_kwik_lifespans, client, session):
            assert (await client.get("/api/v1/openapi.json")).status_code == 200
            context = Context(session=session, user=None)
            assert await crud_users.get_by_email(email="seeded@example.com", context=context)
        """,
    )

    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", timeout=LIMIT_SECONDS)

    result.assert_outcomes(passed=1)


CONNECTIONS_LEFT_OPEN = """
from sqlalchemy import text

from kwik.database import create_async_session

left_open = []


async def test_that_leaves_connections_open(engine, session):
    left_open.append(create_async_session(engine))
    await left_open[0].execute(text("SELECT count(*) AS held FROM users"))
    # One that is in no transaction is not in the way.
    left_open.append(await engine.connect())
    await left_open[1].execute(text("SELECT 1"))
    await left_open[1].rollback()
"""


def test_a_connection_left_open_does_not_hang_the_end_of_the_run(
    pytester: Pytester, settings: BaseKwikSettings, pytester_database: str
) -> None:
    """The tables cannot be dropped while a transaction uses one: that is an error, which names the connection."""
    pytester.makeini(INI)
    pytester.makeconftest(_database_conftest(settings, pytester_database))
    pytester.makepyfile(CONNECTIONS_LEFT_OPEN)

    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", timeout=LIMIT_SECONDS)

    result.assert_outcomes(passed=1, errors=1)
    result.stdout.fnmatch_lines(
        ["*cannot drop the tables*", "  pid *idle in transaction, last statement: SELECT count(?) AS held FROM users"]
    )
    assert sum(line.startswith("  pid ") for line in result.outlines) == 1


async def tables_of(engine: AsyncEngine) -> set[str]:
    """Return the names of the tables in the engine's database."""
    async with engine.connect() as connection:
        names = await connection.scalars(text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'"))
        return set(names)


@pytest.fixture
async def pytester_engine(engine: AsyncEngine, pytester_database: str) -> AsyncGenerator[AsyncEngine, None]:
    """Return an engine on the empty database."""
    created = create_async_engine(engine.url.set(database=pytester_database))
    yield created
    await created.dispose()


async def test_a_database_with_tables_is_left_alone(
    pytester: Pytester, settings: BaseKwikSettings, pytester_database: str, pytester_engine: AsyncEngine
) -> None:
    """The tables are dropped at the end of a run, so one that finds some stops first, and says where and which."""
    async with pytester_engine.begin() as connection:
        await connection.execute(text("CREATE TABLE users (email text)"))
        await connection.execute(text("CREATE TABLE roles (name text)"))
        await connection.execute(text("INSERT INTO users VALUES (:email)"), {"email": REGULAR_USER_EMAIL})
    pytester.makeini(INI)
    pytester.makeconftest(_database_conftest(settings, pytester_database))
    pytester.makepyfile("def test_first(session): pass\ndef test_second(): pass")

    result = await asyncio.to_thread(pytester.runpytest_subprocess, "-p", "no:cacheprovider", timeout=LIMIT_SECONDS)

    assert result.ret == pytest.ExitCode.TESTS_FAILED
    result.assert_outcomes(errors=1)
    address = f"{settings.POSTGRES_SERVER}:{settings.POSTGRES_PORT}"
    result.stdout.fnmatch_lines([f"the database `{pytester_database}` on {address} already has tables roles, users."])
    assert f":{settings.POSTGRES_PASSWORD}@" not in result.stdout.str()
    assert await tables_of(pytester_engine) == {"roles", "users"}
    async with pytester_engine.connect() as connection:
        assert await connection.scalar(text("SELECT email FROM users")) == REGULAR_USER_EMAIL


# A model whose table comes with an enum type and a sequence, and with a type that the application makes itself.
MODEL_WITH_A_TYPE = """

from sqlalchemy import Enum, Sequence
from sqlalchemy.dialects.postgresql import ENUM
from sqlalchemy.orm import Mapped, mapped_column

from kwik.models import Base


class Shelf(Base):
    __tablename__ = "shelves"

    id: Mapped[int] = mapped_column(primary_key=True)
    mood: Mapped[str] = mapped_column(Enum("good", "bad", name="mood"))
    number: Mapped[int] = mapped_column(Sequence("numbers"))
    size: Mapped[str] = mapped_column(ENUM("small", "large", name="size", create_type=False))
"""
OWN_TYPE = "CREATE TYPE size AS ENUM ('small', 'large')"


async def names_in(engine: AsyncEngine) -> set[str]:
    """Return the names of the tables, enum types and sequences in the engine's database."""
    statement = (
        "SELECT relname FROM pg_class WHERE relkind IN ('r', 'S') AND relnamespace = 'public'::regnamespace "
        "UNION SELECT typname FROM pg_type WHERE typtype = 'e' AND typnamespace = 'public'::regnamespace"
    )
    async with engine.connect() as connection:
        return set(await connection.scalars(text(statement)))


@pytest.mark.parametrize(
    ("statement", "name", "found"),
    [
        ("CREATE TYPE mood AS ENUM ('good')", "mood", "types mood"),
        ("CREATE SEQUENCE numbers", "numbers", "sequences numbers"),
    ],
)
async def test_a_type_or_a_sequence_is_left_alone_too(  # noqa: PLR0913, PLR0917 - fixtures and parameters
    pytester: Pytester,
    settings: BaseKwikSettings,
    pytester_database: str,
    pytester_engine: AsyncEngine,
    statement: str,
    name: str,
    found: str,
) -> None:
    """The end of a run drops those of the models with the tables."""
    async with pytester_engine.begin() as connection:
        await connection.execute(text(OWN_TYPE))
        await connection.execute(text(statement))
    pytester.makeini(INI)
    pytester.makeconftest(_database_conftest(settings, pytester_database) + MODEL_WITH_A_TYPE)
    pytester.makepyfile("def test_first(session): pass")

    result = await asyncio.to_thread(pytester.runpytest_subprocess, "-p", "no:cacheprovider", timeout=LIMIT_SECONDS)

    result.assert_outcomes(errors=1)
    result.stdout.fnmatch_lines([f"the database `{pytester_database}` on * already has {found}."])
    assert await names_in(pytester_engine) == {"size", name}


async def test_a_run_leaves_nothing_but_what_it_found(
    pytester: Pytester, settings: BaseKwikSettings, pytester_database: str, pytester_engine: AsyncEngine
) -> None:
    """The types and sequences of the models go with the tables; a type with `create_type=False` is none of them."""
    async with pytester_engine.begin() as connection:
        await connection.execute(text(OWN_TYPE))
    pytester.makeini(INI)
    pytester.makeconftest(_database_conftest(settings, pytester_database) + MODEL_WITH_A_TYPE)
    pytester.makepyfile("def test_first(session): pass")

    result = await asyncio.to_thread(pytester.runpytest_subprocess, "-p", "no:cacheprovider", timeout=LIMIT_SECONDS)

    result.assert_outcomes(passed=1)
    assert await names_in(pytester_engine) == {"size"}


# The one worker holds the tables until the other one has been refused.
SHARED_DATABASE_HOOK = """

@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item):
    report = yield
    if report.failed:
        item.config.rootpath.joinpath("refused").touch()
    return report
"""
SHARED_DATABASE_TESTS = """
import asyncio

import pytest


@pytest.mark.parametrize("worker", [1, 2])
async def test_worker(session, pytestconfig, worker):
    async with asyncio.timeout(60):
        while not pytestconfig.rootpath.joinpath("refused").exists():
            await asyncio.sleep(0.05)
"""


async def test_two_workers_cannot_share_a_database(
    pytester: Pytester, settings: BaseKwikSettings, pytester_database: str, pytester_engine: AsyncEngine
) -> None:
    """The worker that comes second is refused, and leaves the tables to the first one, which drops them at its end."""
    pytester.makeini(INI)
    pytester.makeconftest(_database_conftest(settings, pytester_database) + SHARED_DATABASE_HOOK)
    pytester.makepyfile(SHARED_DATABASE_TESTS)

    result = await asyncio.to_thread(
        pytester.runpytest_subprocess, "-p", "no:cacheprovider", "-n", "2", timeout=LIMIT_SECONDS
    )

    result.assert_outcomes(passed=1, errors=1)
    result.stdout.fnmatch_lines([f"*{pytester_database}*", "*pytest-xdist*"])
    assert await tables_of(pytester_engine) == set()


# A directory's ``kwik_app``: a route answers with a dependency the test can override.
DIRECTORY_APP_CONFTEST = """
import pytest
from fastapi import APIRouter, Depends

from kwik.applications import Kwik


async def app_name() -> str:
    return "{name}"


router = APIRouter()


@router.get("/name")
async def read_name(value: str = Depends(app_name)) -> dict[str, str]:
    return {{"name": value}}


@pytest.fixture(scope="session")
def app_name_dependency():
    return app_name


@pytest.fixture(scope="session")
def kwik_app(settings):
    return Kwik(settings=settings, api_router=router)
"""

DIRECTORY_APP_TEST = """
async def test_client_uses_this_directory_app(client, kwik_app, app_name_dependency):
    assert client.app is kwik_app.app
    assert (await client.get("/api/v1/name")).json() == {{"name": "{name}"}}

    kwik_app.app.dependency_overrides[app_name_dependency] = lambda: "{name}-override"
    try:
        assert (await client.get("/api/v1/name")).json() == {{"name": "{name}-override"}}
    finally:
        del kwik_app.app.dependency_overrides[app_name_dependency]
"""


def test_client_follows_each_directory_kwik_app(
    pytester: Pytester, settings: BaseKwikSettings, pytester_database: str
) -> None:
    """Directories that override ``kwik_app`` differently each get a client for their own application."""
    pytester.makeini(INI)
    pytester.makeconftest(_database_conftest(settings, pytester_database))
    files = {}
    for name in ("first", "second"):
        files[f"{name}/conftest"] = DIRECTORY_APP_CONFTEST.format(name=name)
        files[f"{name}/test_{name}"] = DIRECTORY_APP_TEST.format(name=name)
    pytester.makepyfile(**files)

    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", timeout=LIMIT_SECONDS)

    result.assert_outcomes(passed=2)


def test_every_name_the_api_table_keeps_is_exported(pytestconfig: pytest.Config) -> None:
    """`kwik.testing` and its fixtures package have every public name the API table does not mark as removed."""
    table_path = pytestconfig.rootpath.joinpath(*API_TABLE)
    if not table_path.is_file():
        pytest.skip("the API table is not part of this source distribution")
    symbols = tomllib.loads(table_path.read_text("utf-8"))["symbol"]
    kept = {path for row in symbols if row["fate"] != "removed" for path in (row["name"], *row["aliases"])}

    for package in PUBLIC_PACKAGES:
        module = import_module(package)
        prefix = f"{package}."
        names = {path.removeprefix(prefix) for path in kept if path.startswith(prefix)}
        # A dotted rest is a method or a name of a submodule; a leading underscore marks a fixture that is internal.
        public = {name for name in names if "." not in name}
        assert public
        assert {name for name in public if not hasattr(module, name)} == set()
        assert {name for name in public if not name.startswith("_")} - set(module.__all__) <= {"engine_registry"}
