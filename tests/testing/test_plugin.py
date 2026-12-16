"""Tests for the kwik pytest plugin's fixture wiring: the database starts only for tests that use it."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import select

from kwik.core.enum import Permissions
from kwik.crud import Context, crud_permissions, crud_users
from kwik.models import Permission, User
from kwik.schemas import PermissionDefinition

if TYPE_CHECKING:
    from pytest import Pytester  # noqa: PT013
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
