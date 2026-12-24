"""Tests for the kwik pytest plugin's fixture wiring: the database starts only for tests that use it."""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
from sqlalchemy import select, text

from kwik.core.enum import Permissions
from kwik.crud import Context, crud_permissions, crud_users
from kwik.models import Permission, User
from kwik.schemas import PermissionDefinition
from kwik.testing.fixtures import seed_admin_user

if TYPE_CHECKING:
    from collections.abc import Generator

    from pytest import Pytester  # noqa: PT013
    from sqlalchemy.engine import Engine
    from sqlalchemy.orm import Session

    from kwik.settings import BaseKwikSettings

REGULAR_USER_EMAIL = "regular@example.com"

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
    pytester.makeconftest(NO_CONTAINER_CONFTEST)
    pytester.makepyfile(
        """
        def test_x():
            pass
        """,
    )

    result = pytester.runpytest_subprocess("-p", "no:cacheprovider")

    result.assert_outcomes(passed=1)


# Loads the plugin with a container that only has an address.
ADDRESS_ONLY_CONFTEST = '''
import pytest

pytest_plugins = ("kwik.testing.fixtures",)


class Address:
    """The part of the container that ``settings`` reads."""

    def get_container_host_ip(self) -> str:
        return "container.invalid"

    def get_exposed_port(self, port: int) -> int:
        return 15432


@pytest.fixture(scope="session")
def postgres() -> Address:
    return Address()
'''


def test_settings_name_the_container_with_a_uri_in_the_environment(
    pytester: Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The plugin's ``settings`` point at its container also when ``KWIK_SQLALCHEMY_DATABASE_URI`` is set."""
    monkeypatch.setenv("KWIK_SQLALCHEMY_DATABASE_URI", "postgresql+psycopg://user:password@other.invalid:5432/other")
    pytester.makeconftest(ADDRESS_ONLY_CONFTEST)
    pytester.makepyfile(
        """
        def test_uri(settings):
            uri = "postgresql+psycopg://postgres:root@container.invalid:15432/kwik_test"
            assert settings.SQLALCHEMY_DATABASE_URI == uri
        """,
    )

    result = pytester.runpytest_subprocess("-p", "no:cacheprovider")

    result.assert_outcomes(passed=1)


def test_session_sees_both_seeded_users(session: Session, settings: BaseKwikSettings) -> None:
    """Requesting only ``session`` is enough to find the admin and the regular user."""
    context = Context(session=session, user=None)

    assert crud_users.get_by_email(email=settings.FIRST_SUPERUSER, context=context) is not None
    assert crud_users.get_by_email(email=REGULAR_USER_EMAIL, context=context) is not None


def test_admin_user_fixture_reports_every_permission(admin_user: User) -> None:
    """The fixture object itself, not reloaded through a session, carries the admin's permissions."""
    every_permission = [permission.value for permission in Permissions]
    assert {permission.name for permission in admin_user.permissions} == set(every_permission)
    assert crud_users.has_permissions(user=admin_user, permissions=every_permission)


def test_seed_admin_user_returns_the_existing_admin(
    session: Session, settings: BaseKwikSettings, admin_user: User
) -> None:
    """Seeding again finds the admin the fixture created instead of creating another one."""
    assert seed_admin_user(session=session, settings=settings).id == admin_user.id


def test_admin_user_holds_every_permission(session: Session, admin_user: User) -> None:
    """The seeded admin reaches every permission, and the rows carry the audit columns ``create`` sets."""
    admin = session.get(User, admin_user.id)
    reachable = {permission.name for role in admin.roles for permission in role.permissions}
    assert reachable == {permission.value for permission in Permissions}

    seeded = list(session.scalars(select(Permission).where(Permission.name.in_(reachable))))
    reference = crud_permissions.create(
        obj_in=PermissionDefinition(name="reference.permission"),
        context=Context(session=session, user=admin),
    )
    for permission in seeded:
        assert permission.creator_user_id == reference.creator_user_id == admin.id
        assert permission.last_modifier_user_id == reference.last_modifier_user_id
        assert permission.last_modification_time == reference.last_modification_time
        assert permission.creation_time is not None


@pytest.fixture
def pytester_database(engine: Engine) -> Generator[str, None, None]:
    """
    Create an empty database in this worker's container for one pytester run.

    The run creates and drops its own schema, so it must not share the database this suite uses.
    """
    name = f"kwik_pytester_{uuid4().hex}"
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        connection.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        yield name
    finally:
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            connection.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))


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
        SQLALCHEMY_DATABASE_URI="",
    )
"""


SEEDING_APP_CONFTEST = """
import pytest

from kwik.api.api import api_router
from kwik.applications import Kwik
from kwik.crud import Context, crud_users
from kwik.schemas import UserRegistration


def _seed(session, settings):
    crud_users.create_if_not_exist(
        obj_in=UserRegistration(
            name="seeded", surname="user", email="seeded@example.com", password="seededpassword123"
        ),
        context=Context(session=session, user=None),
        filters={"email": "seeded@example.com"},
    )


@pytest.fixture(scope="session")
def kwik_app(settings):
    return Kwik(settings=settings, api_router=api_router, seed_db=_seed)
"""


def test_client_starts_a_seeding_app_after_the_schema(
    pytester: Pytester, settings: BaseKwikSettings, pytester_database: str
) -> None:
    """A ``kwik_app`` whose lifespan writes to the database works with ``client`` as the worker's first test."""
    pytester.makeconftest(_database_conftest(settings, pytester_database) + SEEDING_APP_CONFTEST)
    pytester.makepyfile(
        """
        from kwik.crud import Context, crud_users


        def test_seeded_user_visible(client, session):
            assert client.get("/api/v1/openapi.json").status_code == 200
            assert crud_users.get_by_email(email="seeded@example.com", context=Context(session=session, user=None))
        """,
    )

    result = pytester.runpytest_subprocess("-p", "no:cacheprovider")

    result.assert_outcomes(passed=1)


# A directory's ``kwik_app``: a route answers with a dependency the test can override.
DIRECTORY_APP_CONFTEST = """
import pytest
from fastapi import APIRouter, Depends

from kwik.applications import Kwik


def app_name() -> str:
    return "{name}"


router = APIRouter()


@router.get("/name")
def read_name(value: str = Depends(app_name)) -> dict[str, str]:
    return {{"name": value}}


@pytest.fixture(scope="session")
def app_name_dependency():
    return app_name


@pytest.fixture(scope="session")
def kwik_app(settings):
    return Kwik(settings=settings, api_router=router)
"""

DIRECTORY_APP_TEST = """
def test_client_uses_this_directory_app(client, kwik_app, app_name_dependency):
    assert client.app is kwik_app.app
    assert client.get("/api/v1/name").json() == {{"name": "{name}"}}

    kwik_app.app.dependency_overrides[app_name_dependency] = lambda: "{name}-override"
    try:
        assert client.get("/api/v1/name").json() == {{"name": "{name}-override"}}
    finally:
        del kwik_app.app.dependency_overrides[app_name_dependency]
"""


def test_client_follows_each_directory_kwik_app(
    pytester: Pytester, settings: BaseKwikSettings, pytester_database: str
) -> None:
    """Directories that override ``kwik_app`` differently each get a client for their own application."""
    pytester.makeconftest(_database_conftest(settings, pytester_database))
    files = {}
    for name in ("first", "second"):
        files[f"{name}/conftest"] = DIRECTORY_APP_CONFTEST.format(name=name)
        files[f"{name}/test_{name}"] = DIRECTORY_APP_TEST.format(name=name)
    pytester.makepyfile(**files)

    result = pytester.runpytest_subprocess("-p", "no:cacheprovider")

    result.assert_outcomes(passed=2)
