"""
Writes that the database may refuse because their values exist already.

A check before a write does not see what another transaction writes at the same time; the unique constraints and unique
indexes of the table do. `refuse_duplicate` gives their refusal the error that the check raises.
"""

from __future__ import annotations

from contextlib import asynccontextmanager, suppress
from typing import TYPE_CHECKING

from sqlalchemy import Index, UniqueConstraint, inspect
from sqlalchemy.exc import IntegrityError, InvalidRequestError

from kwik.exceptions import DuplicatedEntityError

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Collection

    from sqlalchemy.ext.asyncio import AsyncSession

    from kwik.models import Base

__all__ = ["refuse_duplicate"]


def _unique_names(model: type[Base]) -> set[str]:
    """
    Return the names of the unique constraints and unique indexes of `model`'s table, without its primary key.

    With joined inheritance these are the tables of the classes that it derives from, too.
    """
    return {
        unique.name
        for table in inspect(model).tables
        for unique in (*table.constraints, *table.indexes)
        if isinstance(unique, UniqueConstraint) or (isinstance(unique, Index) and unique.unique)
    }


@asynccontextmanager
async def refuse_duplicate(
    session: AsyncSession, model: type[Base], *, constraints: Collection[str] | None = None
) -> AsyncGenerator[None, None]:
    """
    Run the block, which writes rows of `model`, in a savepoint, and flush the session at its end.

    When a unique constraint or unique index of `model` refuses a write, only the savepoint is rolled back: the
    transaction can go on, and the objects that the block had changed are read again; those that were expired before
    the block stay expired, and so does one whose row another transaction has deleted meanwhile. Any other error of the
    database is raised as it is, also when the primary key refuses the row, or a constraint that the model does not
    declare.

    `constraints` are the names of those that make a duplicate, where the block expects only some of them, or one that
    only the database has, as from a migration. Without them it is every one that `model` declares.

    Each call sends a savepoint and what is pending, which counts in a loop over many rows.

    Raises:
        DuplicatedEntityError: If a row with the same unique values exists. Its ``constraint`` is the name of the
            constraint. A note, which the traceback shows, names the model too, and no value of the row.
        TypeError: If `constraints` is a single name, and not a collection of them.

    """
    if isinstance(constraints, str):
        msg = f"constraints takes a collection of names, as {{{constraints!r}}}"
        raise TypeError(msg)
    # `begin_nested` flushes too: what was pending before the block is not part of it.
    await session.flush()
    expired_before = {inspect(held) for held in session.identity_map.values() if inspect(held).expired}
    try:
        async with session.begin_nested():
            yield
            await session.flush()
    except IntegrityError as error:
        violated = getattr(getattr(error.orig, "diag", None), "constraint_name", None)
        if violated not in (_unique_names(model) if constraints is None else constraints):
            raise
        expired = [held for held in session.identity_map.values() if inspect(held).expired]
        for held in expired:
            if inspect(held) not in expired_before:
                with suppress(InvalidRequestError):  # "Could not refresh instance": its row is gone
                    await session.refresh(held)
        refusal = DuplicatedEntityError(constraint=violated)
        refusal.add_note(f"{model.__name__}: {violated} refuses a second row with the same values")
        raise refusal from error
