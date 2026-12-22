"""Fixtures for the tests of the 2.0 testing package."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlalchemy import select

from kwik._next.testing.seed import ADMIN_ROLE
from kwik.models import Role
from tests._next.testing.inner_run import CONFTEST, HOST_VARIABLE, INI, PORT_VARIABLE
from tests._next.testing.role_app import role_application

if TYPE_CHECKING:
    from kwik._next.applications import Kwik
    from kwik.database import KwikAsyncSession
    from kwik.settings import BaseKwikSettings


@pytest.fixture(scope="session")
def role_app(settings: BaseKwikSettings) -> Kwik:
    """Return an application with a health check and endpoints on roles; a module overrides `kwik_app` with it."""
    return role_application(settings)


@pytest.fixture
async def admin_role(session: KwikAsyncSession) -> Role:
    """Return the seeded admin role, held by the test's session."""
    return (await session.scalars(select(Role).where(Role.name == ADMIN_ROLE))).one()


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
