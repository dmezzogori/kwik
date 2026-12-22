"""Tests for the connection the time zone check opens, for sync and async engines."""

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


@pytest.mark.parametrize(
    ("driver_name", "checked_driver_name", "connect_arguments"),
    [
        ("postgresql+psycopg", "postgresql+psycopg", TIME_LIMITS),
        ("postgresql+psycopg2", "postgresql+psycopg2", TIME_LIMITS),
        ("postgresql+pg8000", "postgresql+pg8000", {}),
        ("postgresql+psycopg_async", "postgresql+psycopg", TIME_LIMITS),
        ("postgresql+asyncpg", "postgresql+psycopg", TIME_LIMITS),
    ],
)
def test_check_connection_for_each_driver(
    driver_name: str, checked_driver_name: str, connect_arguments: dict[str, object]
) -> None:
    """
    A sync engine keeps its URL and an async one gets the sync driver; a driver that accepts time limits gets them.

    The dialect class gives what the check reads from an engine, so the drivers need not be installed.
    """
    url = make_url(f"{driver_name}://{LOCATION}")
    engine = SimpleNamespace(url=url, dialect=url.get_dialect())

    assert _check_url(engine) == make_url(f"{checked_driver_name}://{LOCATION}")  # type: ignore[arg-type]
    assert _check_connect_arguments(engine) == connect_arguments  # type: ignore[arg-type]
