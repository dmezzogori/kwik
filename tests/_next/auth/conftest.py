"""
Fixtures for the kwik.auth tests.

These tests need no database. The kwik pytest plugin's ``settings`` fixture depends on the
PostgreSQL container, and ``tests/auth/test_service.py`` requests it; overriding it here keeps the
container out of this package.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from kwik._next.auth import InMemoryAuthSessionStore
from kwik.settings import BaseKwikSettings


@pytest.fixture(scope="session")
def settings() -> BaseKwikSettings:
    """Build settings from the environment, with no database container behind them."""
    return BaseKwikSettings()


@pytest.fixture
def store() -> InMemoryAuthSessionStore:
    """Return an empty in-memory session store."""
    return InMemoryAuthSessionStore()


@pytest.fixture
def now() -> datetime:
    """
    Return the current time in whole seconds.

    Every token minted in these tests is decoded and PyJWT checks ``exp`` against the wall
    clock, so the injected clock has to be close to it.
    """
    return datetime.now(UTC).replace(microsecond=0)
