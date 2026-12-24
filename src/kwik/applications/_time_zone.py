"""
The check that the database time zone is UTC, which the application runs at start-up, and with it that of `_tables`.

The check reads only the URL and the dialect of the application's engine, and opens one short-lived sync connection of
its own, never one of the engine's pool. So it does not see what the application sets on its engine in another way, as a
time zone or a search path in a callback of `kwik.database.on_engine_created`: with such a search path it says nothing
about the tables of kwik, or looks at others of their names.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import anyio
import anyio.from_thread
import anyio.to_thread
from sqlalchemy import create_engine as sqlalchemy_create_engine
from sqlalchemy import text
from sqlalchemy.pool import NullPool

from kwik.applications._tables import _read_missing_names, _warn_if_names_are_missing
from kwik.logging import logger

if TYPE_CHECKING:
    from sqlalchemy import Connection
    from sqlalchemy.engine import URL
    from sqlalchemy.ext.asyncio import AsyncEngine

UTC_TIME_ZONES = frozenset({"UTC", "Etc/UTC"})
TIME_ZONE_CHECK_CONNECT_TIMEOUT_SECONDS = 5
# The bound on the whole check is a little larger than the connection timeout, so the timeout normally fires first.
TIME_ZONE_CHECK_TIMEOUT_SECONDS = TIME_ZONE_CHECK_CONNECT_TIMEOUT_SECONDS + 1
TIME_ZONE_CHECK_TIMEOUT_MS = TIME_ZONE_CHECK_TIMEOUT_SECONDS * 1000
# The check connects synchronously, from a worker thread, so it uses this sync driver, a dependency of kwik, whatever
# async driver the URL names. The URL's options stay as they are: one that psycopg does not know, such as another
# driver's `?ssl=require`, makes the check fail, which is only logged at debug level.
SYNC_DRIVER_NAME = "postgresql+psycopg"


def _check_url(engine: AsyncEngine) -> URL:
    """Return the URL the check connects to: the engine's, with the sync driver."""
    return engine.url.set(drivername=SYNC_DRIVER_NAME)


def _check_connect_arguments(engine: AsyncEngine) -> dict[str, object]:
    """Return the time limits of the connection and its statement, with the start-up options that the URL has."""
    options = " ".join(
        part for part in (engine.url.query.get("options"), f"-c statement_timeout={TIME_ZONE_CHECK_TIMEOUT_MS}") if part
    )
    return {"connect_timeout": TIME_ZONE_CHECK_CONNECT_TIMEOUT_SECONDS, "options": options}


def _read_database_time_zone(connection: Connection) -> str | None:
    """Read the time zone of the database."""
    return connection.scalar(text("SHOW timezone"))


def _warn_if_time_zone_is_not_utc(time_zone: str | None) -> None:
    """Warn when `time_zone`, that of the database, is not UTC, which kwik assumes for its naive timestamps."""
    if time_zone not in UTC_TIME_ZONES:
        logger.warning(
            "Database time zone is {!r}, not UTC. Kwik stores naive UTC timestamps and assumes a UTC database "
            "time zone; set the database time zone to UTC.",
            time_zone,
        )


def _read_and_warn(engine: AsyncEngine) -> None:
    """
    Read the database time zone, and what the tables of kwik lack, over a short-lived connection, and warn about each.

    The first warning comes before the second statement runs, so it does not depend on it. The connection gives up after
    a few seconds, and so do its statements; the connection timeout does not cover DNS resolution of the host name,
    which the overall bound of the caller does. When that bound has given up on this thread, it logs nothing any more.
    """
    check_engine = sqlalchemy_create_engine(
        _check_url(engine),
        poolclass=NullPool,
        connect_args=_check_connect_arguments(engine),
    )
    try:
        with check_engine.connect() as connection:
            time_zone = _read_database_time_zone(connection)
            anyio.from_thread.check_cancelled()
            _warn_if_time_zone_is_not_utc(time_zone)
            missing = _read_missing_names(connection)
            anyio.from_thread.check_cancelled()
            _warn_if_names_are_missing(missing)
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


async def _check_database(engine: AsyncEngine) -> None:
    """
    Warn when a PostgreSQL database time zone is not UTC, and when the tables of kwik are not migrated to 2.0.

    Kwik stores naive UTC timestamps and assumes the database time zone is UTC. The check, which only exists for
    PostgreSQL, runs in a worker thread and is bounded in time. Any error, or no answer in time, is only logged at
    debug level: start-up continues and fails later where it matters.
    """
    if engine.dialect.name != "postgresql":
        return
    try:
        with anyio.fail_after(TIME_ZONE_CHECK_TIMEOUT_SECONDS):
            await anyio.to_thread.run_sync(_read_and_warn, engine, abandon_on_cancel=True)
    except TimeoutError:
        logger.debug(
            "The check of the database time zone and of the tables of kwik did not answer within {} seconds.",
            TIME_ZONE_CHECK_TIMEOUT_SECONDS,
        )
    except Exception as error:  # noqa: BLE001
        logger.debug("Could not read the database time zone or the tables of kwik: {}", _failure_reason(error))
