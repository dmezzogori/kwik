"""
The check that the database time zone is UTC, which the application runs at start-up.

It lives in a module of its own, shared by the 1.x and the 2.0 application. It takes a sync or an async engine and
reads only its URL and dialect: the check opens one short-lived sync connection of its own, never one of the engine's
pool.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import anyio
import anyio.to_thread
from sqlalchemy import create_engine as sqlalchemy_create_engine
from sqlalchemy import text
from sqlalchemy.pool import NullPool

from kwik.logging import logger

if TYPE_CHECKING:
    from sqlalchemy.engine import URL, Engine
    from sqlalchemy.ext.asyncio import AsyncEngine

UTC_TIME_ZONES = frozenset({"UTC", "Etc/UTC"})
TIME_ZONE_CHECK_CONNECT_TIMEOUT_SECONDS = 5
# The bound on the whole check is a little larger than the connection timeout, so the timeout normally fires first.
TIME_ZONE_CHECK_TIMEOUT_SECONDS = TIME_ZONE_CHECK_CONNECT_TIMEOUT_SECONDS + 1
TIME_ZONE_CHECK_TIMEOUT_MS = TIME_ZONE_CHECK_TIMEOUT_SECONDS * 1000
# Drivers that accept `connect_timeout` and the `options` start-up parameter.
TIME_LIMIT_DRIVERS = frozenset({"psycopg", "psycopg2"})
# The check connects synchronously, from a worker thread, so for an async engine it uses this sync driver, a dependency
# of kwik, whatever async driver the URL names. The URL's options stay as they are: one that psycopg does not know, such
# as another driver's `?ssl=require`, makes the check fail, which is only logged at debug level.
SYNC_DRIVER_NAME = "postgresql+psycopg"


def _check_url(engine: Engine | AsyncEngine) -> URL:
    """Return the URL the check connects to: the engine's, with a sync driver when the engine is async."""
    return engine.url.set(drivername=SYNC_DRIVER_NAME) if engine.dialect.is_async else engine.url


def _check_connect_arguments(engine: Engine | AsyncEngine) -> dict[str, object]:
    """Return the connection and statement time limits for the drivers that accept them, otherwise nothing."""
    if not engine.dialect.is_async and engine.dialect.driver not in TIME_LIMIT_DRIVERS:
        return {}
    options = " ".join(
        part for part in (engine.url.query.get("options"), f"-c statement_timeout={TIME_ZONE_CHECK_TIMEOUT_MS}") if part
    )
    return {"connect_timeout": TIME_ZONE_CHECK_CONNECT_TIMEOUT_SECONDS, "options": options}


def _read_database_time_zone(engine: Engine | AsyncEngine) -> str | None:
    """
    Read the database time zone over a short-lived connection that gives up after a few seconds.

    The connection and the statement are time-limited; the connection timeout does not cover DNS resolution of
    the host name, which the overall bound of the caller does.
    """
    check_engine = sqlalchemy_create_engine(
        _check_url(engine),
        poolclass=NullPool,
        connect_args=_check_connect_arguments(engine),
    )
    try:
        with check_engine.connect() as connection:
            return connection.scalar(text("SHOW timezone"))
    finally:
        check_engine.dispose()


def _failure_reason(error: Exception) -> str:
    """
    Describe an error by its type and the first line of its message, never by its traceback.

    The traceback's frame locals would carry the connection parameters, the password included.
    """
    cause = getattr(error, "orig", None) or error
    lines = str(cause).splitlines()
    return f"{type(cause).__name__}: {lines[0]}" if lines else type(cause).__name__


async def _warn_if_database_time_zone_is_not_utc(engine: Engine | AsyncEngine) -> None:
    """
    Warn when a PostgreSQL database time zone is not UTC.

    Kwik stores naive UTC timestamps and assumes the database time zone is UTC. The check, which only exists for
    PostgreSQL, runs in a worker thread and is bounded in time. Any error, or no answer in time, is only logged at
    debug level: start-up continues and fails later where it matters.
    """
    if engine.dialect.name != "postgresql":
        return
    try:
        with anyio.fail_after(TIME_ZONE_CHECK_TIMEOUT_SECONDS):
            time_zone = await anyio.to_thread.run_sync(_read_database_time_zone, engine, abandon_on_cancel=True)
    except TimeoutError:
        logger.debug(
            "The database time zone check did not answer within {} seconds.",
            TIME_ZONE_CHECK_TIMEOUT_SECONDS,
        )
        return
    except Exception as error:  # noqa: BLE001
        logger.debug("Could not read the database time zone: {}", _failure_reason(error))
        return
    if time_zone not in UTC_TIME_ZONES:
        logger.warning(
            "Database time zone is {!r}, not UTC. Kwik stores naive UTC timestamps and assumes a UTC database "
            "time zone; set the database time zone to UTC.",
            time_zone,
        )
