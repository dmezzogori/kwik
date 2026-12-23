"""Tests for the connection the time zone check opens."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy.engine import make_url

from kwik.applications._time_zone import (
    TIME_ZONE_CHECK_CONNECT_TIMEOUT_SECONDS,
    TIME_ZONE_CHECK_TIMEOUT_MS,
    _check_connect_arguments,
    _check_url,
)

LOCATION = "user:secret@db.test:5433/app"
TIME_LIMITS = {
    "connect_timeout": TIME_ZONE_CHECK_CONNECT_TIMEOUT_SECONDS,
    "options": f"-c statement_timeout={TIME_ZONE_CHECK_TIMEOUT_MS}",
}


@pytest.mark.parametrize("driver_name", ["postgresql+psycopg", "postgresql+psycopg_async", "postgresql+asyncpg"])
def test_check_connection_for_each_driver(driver_name: str) -> None:
    """
    Whatever driver the engine has, the check connects to its database with the sync one, with time limits.

    The check reads only the URL here, so the drivers need not be installed.
    """
    engine = SimpleNamespace(url=make_url(f"{driver_name}://{LOCATION}"))

    assert _check_url(engine) == make_url(f"postgresql+psycopg://{LOCATION}")  # type: ignore[arg-type]
    assert _check_connect_arguments(engine) == TIME_LIMITS  # type: ignore[arg-type]
