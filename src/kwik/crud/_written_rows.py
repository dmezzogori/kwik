"""
Rows that are read and locked where a flush would write them, but without a flush.

A session may send all but its flushes to a replica, which can lag behind and lock nothing. What decides whether an auth
session is opened, or a link to an external login removed, is read here instead. No listener of the application hears
of it, as one would of a flush.
"""

from typing import TYPE_CHECKING, Any, NamedTuple

from sqlalchemy import and_, column, func, inspect, select, table, update

from kwik._sqlalchemy_private import connection_of_a_flush, where_a_flush_writes
from kwik.database import _session_itself

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy import ColumnElement, FromClause, Label, Row, Select
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.orm import Session

__all__ = ["ReadParts", "WrittenRow", "named", "read_parts", "written_object", "written_rows"]

_TYPES = table("pg_type", column("oid"), column("typrelid"), schema="pg_catalog")


class ReadParts(NamedTuple):
    """What the statements of a `WrittenRow` are made of."""

    row: FromClause
    # Whether PostgreSQL allows `SELECT ... FOR UPDATE` on the row, policies aside.
    may_update: Label[bool]


def read_parts(of: FromClause, name: str) -> ReadParts:
    """Return the parts for the table `of`, which has the `name` in the statements."""
    row = of.alias(name)
    # PostgreSQL gives a whole row the type of the table or view that it comes from. So nothing has to name that, with
    # its schema and quotes, or needs the system columns, which a view has not.
    relation = select(_TYPES.c.typrelid).where(_TYPES.c.oid == func.pg_typeof(row.table_valued())).correlate(row)
    may_update = and_(
        func.current_setting("transaction_read_only") == "off",
        func.has_any_column_privilege(relation.scalar_subquery(), "UPDATE"),
    ).label("may_update")
    return ReadParts(row, may_update)


def named(attribute: Any, name: str) -> Any:  # noqa: ANN401 - an attribute of a class, and what a statement selects
    """
    Return what `select` takes for an attribute of a class, so that the rows have it as `name`.

    Outside of the ORM they have the name of the column in the database, which may be another one. So has a synonym or a
    hybrid property.
    """
    return attribute if getattr(attribute, "name", None) == name else attribute.label(name)


async def written_rows(session: AsyncSession, model: type, statement: Select) -> Sequence[Row]:
    """Return what `statement` finds on the connection to which a flush would write a `model`."""

    def fetch(sync_session: Session) -> Sequence[Row]:
        # The `UPDATE` is for a `get_bind` that goes by the kind of the statement.
        connection = connection_of_a_flush(sync_session, mapper=inspect(model), clause=update(model))
        return connection.execute(statement).all()

    return await _session_itself(session).run_sync(fetch)


async def written_object[M](session: AsyncSession, model: type[M], key: object) -> M | None:
    """
    Return the object with a primary key, read again on the connection to which a flush would write it.

    The rules of the session hold, as a ``with_loader_criteria`` that an application adds to each statement.
    """

    def get(sync_session: Session) -> M | None:
        with where_a_flush_writes(sync_session):
            return sync_session.get(model, key, populate_existing=True)

    return await _session_itself(session).run_sync(get)


class WrittenRow:
    """One row, which is read, and locked where the database allows it."""

    def __init__(
        self,
        session: AsyncSession,
        model: type,
        parts: ReadParts,
        *,
        columns: Sequence[ColumnElement],
        where: Sequence[ColumnElement[bool]],
    ) -> None:
        """Keep which row it is and what is read of it, and the session whose transaction has the lock."""
        self._session = session
        self._model = model
        self._parts = parts
        self._statement = select(*columns).where(*where)
        self._can_be_locked: bool | None = None

    async def _fetch(self, statement: Select) -> Row | None:
        """Return the row that a statement finds."""
        rows = await written_rows(self._session, self._model, statement)
        return rows[0] if rows else None

    async def read(self) -> Row | None:
        """Return what the row has now, or None when it is gone."""
        row = await self._fetch(self._statement.add_columns(self._parts.may_update))
        self._can_be_locked = row is not None and row.may_update
        return row

    async def lock(self) -> Row | None:
        """
        Lock the row until the transaction ends, and return what it has.

        A database that lets a request read the row need not let it lock the row. Then the row is only read, and
        `_say_unlocked` is called. `read` knows beforehand whether the transaction is read-only or the role may not
        update the table, since to try it would be an error that ends the transaction. When row-level security is the
        reason, the lock finds no row, as if it was gone.
        """
        if self._can_be_locked is None:
            await self.read()
        locking = self._statement.with_for_update(key_share=True)
        row = await self._fetch(locking) if self._can_be_locked else None
        if row is None and (row := await self.read()) is not None:
            self._say_unlocked(
                "its transaction is read-only there, or its role may not update the table"
                if not self._can_be_locked
                else "no policy of the table shows it the row for an update"
            )
        return row

    def _say_unlocked(self, why: str) -> None:
        """Do what is right for a row that was read and not locked: nothing, unless a derived class says so."""
