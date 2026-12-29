"""Fixtures for the tests of the testing package."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from kwik.models import Role, RolePermission
from kwik.testing.seed import ADMIN_ROLE
from tests.support import admin_headers_for
from tests.testing.inner_run import CONFTEST, DATABASE_VARIABLE, HOST_VARIABLE, INI, PORT_VARIABLE
from tests.testing.role_app import role_application

if TYPE_CHECKING:
    from kwik.applications import Kwik
    from kwik.database import KwikAsyncSession
    from kwik.models import User
    from kwik.settings import BaseKwikSettings
    from kwik.testing.client import KwikClient
    from kwik.testing.fixtures.factories import PermissionFactory

ROLE_NAME = "kwik-test-role"
PERMISSION_NAMES = ["kwik-test:read", "kwik-test:write"]
# With one of these set, pytest does not shorten the messages in its short summary.
CI_VARIABLES = ("CI", "BUILD_NUMBER")
# The width that pytest takes where there is no terminal.
OUTPUT_COLUMNS = "80"


@pytest.fixture(scope="session")
def role_app(settings: BaseKwikSettings) -> Kwik:
    """Return an application with a health check and endpoints on roles; a module overrides `kwik_app` with it."""
    return role_application(settings)


@pytest.fixture
async def admin_role(session: KwikAsyncSession) -> Role:
    """Return the seeded admin role, held by the test's session."""
    return (await session.scalars(select(Role).where(Role.name == ADMIN_ROLE))).one()


@pytest.fixture
async def role(session: KwikAsyncSession, admin_user: User) -> Role:
    """Return a new role that the test's session holds and has flushed, in a transaction that is still open."""
    role = Role(name=ROLE_NAME, is_active=True, creator_user_id=admin_user.id)
    session.add(role)
    await session.flush()
    return role


@pytest.fixture
async def role_with_permissions(
    session: KwikAsyncSession, role: Role, permission_factory: PermissionFactory, admin_user: User
) -> Role:
    """Return `role` with the permissions `PERMISSION_NAMES`, loaded."""
    for name in PERMISSION_NAMES:
        permission = await permission_factory(name=name)
        session.add(RolePermission(role_id=role.id, permission_id=permission.id, creator_user_id=admin_user.id))
    await session.flush()
    statement = select(Role).where(Role.id == role.id).options(selectinload(Role.permissions))
    return (await session.scalars(statement)).one()


@pytest.fixture
async def admin_headers(client: KwikClient, admin_user: User) -> dict[str, str]:
    """Return the headers of requests as the seeded admin."""
    return await admin_headers_for(client, admin_user)


@pytest.fixture
def pytester(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> pytest.Pytester:
    """
    Return pytest's `pytester`, whose runs print the same on a CI server, and with any `COLUMNS`, as anywhere else.

    There, and in wide lines, the short summary repeats the messages of the errors, so a test that counts lines finds
    them twice. `pytester` itself turns the colours off.
    """
    for name in CI_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("COLUMNS", OUTPUT_COLUMNS)
    return pytester


@pytest.fixture
def inner_project(
    pytester: pytest.Pytester,
    monkeypatch: pytest.MonkeyPatch,
    settings: BaseKwikSettings,
    session: KwikAsyncSession,  # noqa: ARG001 - the outer run creates the tables and the seeded users first
) -> pytest.Pytester:
    """Return a pytest project whose tests run, in a process of their own, on this run's database."""
    monkeypatch.setenv(HOST_VARIABLE, settings.POSTGRES_SERVER)
    monkeypatch.setenv(PORT_VARIABLE, str(settings.POSTGRES_PORT))
    monkeypatch.setenv(DATABASE_VARIABLE, settings.POSTGRES_DB)
    pytester.makeini(INI)
    pytester.makeconftest(CONFTEST)
    return pytester
