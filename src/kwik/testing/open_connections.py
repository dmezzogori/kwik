"""The open connections to a database, for the failures about what they are in the way of."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import text

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from sqlalchemy.engine import Row
    from sqlalchemy.ext.asyncio import AsyncConnection

# Only clients: PostgreSQL itself stops an autovacuum worker that is in the way.
_OPEN_CONNECTIONS = text(
    "SELECT pid, application_name, state, query FROM pg_stat_activity "
    "WHERE datname = :database AND backend_type = 'client backend' AND pid <> pg_backend_pid() ORDER BY pid"
)


async def open_connections(connection: AsyncConnection, database: str) -> Sequence[Row]:
    """Return process id, application name, state and last statement of the clients of `database` but `connection`."""
    return (await connection.execute(_OPEN_CONNECTIONS, {"database": database})).all()


def describe_connections(rows: Iterable[Row]) -> str:
    """Return a line for each of the rows of `open_connections`."""
    return "\n".join(
        f"  pid {pid}, application {name!r}, {state}, last statement: {' '.join((query or '').split())}"
        for pid, name, state, query in rows
    )


__all__ = ["describe_connections", "open_connections"]
