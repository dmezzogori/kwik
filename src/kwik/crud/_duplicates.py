"""
Writes that the database may refuse because their values exist already.

A check before a write does not see what another transaction writes at the same time; the unique constraints and unique
indexes of the table do. `refuse_duplicate` gives their refusal the error that the check raises.
"""

from __future__ import annotations

from contextlib import asynccontextmanager, suppress
from typing import TYPE_CHECKING

from sqlalchemy import UniqueConstraint, inspect
from sqlalchemy.exc import IntegrityError, InvalidRequestError

from kwik.exceptions import DuplicatedEntityError

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from sqlalchemy.ext.asyncio import AsyncSession

    from kwik.models import Base

__all__ = ["refuse_duplicate"]


def _unique_names(model: type[Base]) -> set[str]:
    """Return the names of the unique constraints and unique indexes of `model`'s table, without its primary key."""
    table = model.__table__
    constraints = {constraint.name for constraint in table.constraints if isinstance(constraint, UniqueConstraint)}
    return constraints | {index.name for index in table.indexes if index.unique}


@asynccontextmanager
async def refuse_duplicate(session: AsyncSession, model: type[Base]) -> AsyncGenerator[None, None]:
    """
    Run the block, which writes rows of `model`, in a savepoint, and flush the session at its end.

    When a unique constraint or unique index of `model` refuses a write, only the savepoint is rolled back: the
    transaction can go on, and the objects that the block had changed are read again; those that were expired before
    the block stay expired, and so does one whose row another transaction has deleted meanwhile. Any other error of the
    database is raised as it is, also when the primary key refuses the row, or a constraint that the model does not
    declare.

    Raises:
        DuplicatedEntityError: If a row with the same unique values exists. A note, which the traceback shows, names the
            model and the constraint, and no value of the row.

    """
    # `begin_nested` flushes too: what was pending before the block is not part of it.
    await session.flush()
    expired_before = {inspect(held) for held in session.identity_map.values() if inspect(held).expired}
    try:
        async with session.begin_nested():
            yield
            await session.flush()
    except IntegrityError as error:
        violated = getattr(getattr(error.orig, "diag", None), "constraint_name", None)
        if violated not in _unique_names(model):
            raise
        expired = [held for held in session.identity_map.values() if inspect(held).expired]
        for held in expired:
            if inspect(held) not in expired_before:
                with suppress(InvalidRequestError):  # "Could not refresh instance": its row is gone
                    await session.refresh(held)
        refusal = DuplicatedEntityError()
        refusal.add_note(f"{model.__name__}: {violated} refuses a second row with the same values")
        raise refusal from error
