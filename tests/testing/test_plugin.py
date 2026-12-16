"""Tests for the kwik pytest plugin's fixture wiring: the database starts only for tests that use it."""

from __future__ import annotations

from typing import TYPE_CHECKING

from kwik.crud import Context, crud_users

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
