"""Tests for the bcrypt memo the kwik pytest plugin installs and its ``real_bcrypt`` opt-out."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from kwik._next.security import get_password_hash, verify_password
from tests._next.testing.inner_run import INI, LIMIT_SECONDS

if TYPE_CHECKING:
    from pytest import Pytester  # noqa: PT013

EXPECTED_COST_PREFIX = "$2b$12$"
PASSWORD = "x-pass-1"
OTHER_PASSWORD = "x-pass-2"

# The memo tests use no database, so a ``postgres`` that fails is a guard: if any fixture
# started the container, the subprocess would error instead of passing.
PYTESTER_CONFTEST = '''
import pytest

pytest_plugins = ("kwik._next.testing.fixtures",)


@pytest.fixture(scope="session")
def postgres() -> None:
    """Fail if anything starts the plugin's container."""
    pytest.fail("postgres started")
'''


def test_equal_passwords_hash_equal_under_memo() -> None:
    """Under the memo equal passwords share a salt, so they share a hash."""
    assert get_password_hash(PASSWORD) == get_password_hash(PASSWORD)


def test_distinct_passwords_hash_distinct_under_memo() -> None:
    """The memo shares salts, not hashes: different passwords still hash differently."""
    assert get_password_hash(PASSWORD) != get_password_hash(OTHER_PASSWORD)


def test_memo_values_are_real_cost_12_hashes() -> None:
    """Memoized hashes carry the production cost and verify like any other hash."""
    hashed = get_password_hash(PASSWORD)

    assert hashed.startswith(EXPECTED_COST_PREFIX)
    assert verify_password(PASSWORD, hashed)
    assert not verify_password(OTHER_PASSWORD, hashed)


@pytest.mark.real_bcrypt
def test_real_bcrypt_marker_gives_distinct_salts() -> None:
    """A test marked ``real_bcrypt`` gets fresh salts, so equal passwords hash differently."""
    first = get_password_hash(PASSWORD)
    second = get_password_hash(PASSWORD)

    assert first != second
    assert verify_password(PASSWORD, first)
    assert verify_password(PASSWORD, second)


def test_memo_restored_after_real_bcrypt(pytester: Pytester) -> None:
    """The memo is back on for the first test that follows a ``real_bcrypt`` one."""
    pytester.makeini(INI)
    pytester.makeconftest(PYTESTER_CONFTEST)
    pytester.makepyfile(
        f"""
        import pytest

        from kwik._next.security import get_password_hash


        @pytest.mark.real_bcrypt
        def test_real():
            assert get_password_hash({PASSWORD!r}) != get_password_hash({PASSWORD!r})


        def test_memoized():
            assert get_password_hash({PASSWORD!r}) == get_password_hash({PASSWORD!r})
        """,
    )

    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", timeout=LIMIT_SECONDS)

    result.assert_outcomes(passed=2)


def test_real_bcrypt_marker_registered(pytester: Pytester) -> None:
    """The plugin registers the marker, so ``--strict-markers`` accepts it."""
    pytester.makeini(INI)
    pytester.makeconftest(PYTESTER_CONFTEST)
    pytester.makepyfile(
        """
        import pytest


        @pytest.mark.real_bcrypt
        def test_marked():
            pass
        """,
    )

    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", "--strict-markers", timeout=LIMIT_SECONDS)

    result.assert_outcomes(passed=1)
