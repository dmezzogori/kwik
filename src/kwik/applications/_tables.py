"""
The check that the tables of kwik have the unique indexes and constraints of 2.0.

It runs at start-up with one statement, on the connection of the time zone check. Without them the application starts
and seems to work, but nothing keeps a name or an assignment from being written twice.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import text

from kwik._removed_names import MIGRATION_GUIDE
from kwik.crud._duplicates import _unique_names
from kwik.logging import logger
from kwik.models import Permission, Role, RolePermission, UserRole

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy import Connection

_NAMES = [
    (model.__tablename__, name)
    for model in (Permission, Role, RolePermission, UserRole)
    for name in sorted(_unique_names(model))
]

# `to_regclass` finds a table by the search path, as a statement does, and gives null for none. An application without
# the tables of kwik may have a `roles` or `permissions` of its own, so nothing is missing unless all four exist. A
# unique constraint is an index of its name, so one look at the indexes covers both.
_MISSING_NAMES = text("""
    SELECT wanted.name
    FROM unnest(CAST(:tables AS text[]), CAST(:names AS text[])) WITH ORDINALITY AS wanted (table_name, name, position)
    WHERE (SELECT bool_and(to_regclass(name) IS NOT NULL) FROM unnest(CAST(:tables AS text[])) AS name) AND NOT EXISTS (
        SELECT FROM pg_index JOIN pg_class ON pg_class.oid = pg_index.indexrelid
        WHERE pg_index.indrelid = to_regclass(wanted.table_name)
            AND pg_class.relname = wanted.name AND pg_index.indisunique AND pg_index.indisvalid
    )
    ORDER BY wanted.position
""")


def _read_missing_names(connection: Connection) -> Sequence[str]:
    """Return the unique indexes and constraints that the tables of kwik lack: none unless all the tables exist."""
    parameters = {"tables": [table for table, _ in _NAMES], "names": [name for _, name in _NAMES]}
    return connection.scalars(_MISSING_NAMES, parameters).all()


def _warn_if_names_are_missing(missing: Sequence[str]) -> None:
    """Warn that the unique indexes and constraints `missing` are not in the database, if there are any."""
    if missing:
        logger.warning(
            "The tables of kwik lack the unique indexes or constraints {}. Until a migration adds them, a name or an "
            "assignment can be written twice, and requests that read it fail; see the migration guide: {}",
            ", ".join(missing),
            f"{MIGRATION_GUIDE}#tables",
        )
