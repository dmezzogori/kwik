"""Fixtures for the tests of the 2.0 testing package."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from kwik._next.testing.seed import ADMIN_ROLE
from kwik.models import Role, RolePermission
from tests._next.support import admin_headers_for
from tests._next.testing.inner_run import CONFTEST, HOST_VARIABLE, INI, PORT_VARIABLE
from tests._next.testing.role_app import role_application

if TYPE_CHECKING:
    from kwik._next.applications import Kwik
    from kwik._next.testing.client import KwikClient
    from kwik._next.testing.fixtures.factories import PermissionFactory
    from kwik.database import KwikAsyncSession
    from kwik.models import User
    from kwik.settings import BaseKwikSettings

ROLE_NAME = "kwik-test-role"
PERMISSION_NAMES = ["kwik-test:read", "kwik-test:write"]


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
def inner_project(
    pytester: pytest.Pytester,
    monkeypatch: pytest.MonkeyPatch,
    settings: BaseKwikSettings,
    session: KwikAsyncSession,  # noqa: ARG001 - the outer run creates the tables and the seeded users first
) -> pytest.Pytester:
    """Return a pytest project whose tests run, in a process of their own, on this run's database."""
    monkeypatch.setenv(HOST_VARIABLE, settings.POSTGRES_SERVER)
    monkeypatch.setenv(PORT_VARIABLE, str(settings.POSTGRES_PORT))
    pytester.makeini(INI)
    pytester.makeconftest(CONFTEST)
    return pytester
