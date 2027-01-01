"""`savepoint` undoes what its block has written when that raises, and leaves objects that can be read."""

from typing import TYPE_CHECKING

import pytest
from sqlalchemy import inspect, select

from kwik.crud._duplicates import savepoint
from tests.crud.models_for_tests import Parent

if TYPE_CHECKING:
    from kwik.database import KwikAsyncSession

NAME = "before"
CHANGED = "changed"


class RefusedError(Exception):
    """An error that has nothing to do with the database."""


@pytest.fixture
async def parents(session: KwikAsyncSession) -> tuple[Parent, Parent]:
    """Return two rows that the session holds."""
    both = Parent(name=NAME), Parent(name=NAME)
    session.add_all(both)
    await session.flush()
    for parent in both:
        await session.refresh(parent)
    return both


async def test_what_the_block_has_written_is_undone(session: KwikAsyncSession, parents: tuple[Parent, Parent]) -> None:
    """The object that it has changed can be read, one that was expired before stays so, and the session goes on."""
    changed, expired = parents
    session.expire(expired)

    with pytest.raises(RefusedError):  # noqa: PT012 - the block is what is tested
        async with savepoint(session):
            changed.name = CHANGED
            session.add(Parent(name=CHANGED))
            await session.flush()
            raise RefusedError

    assert changed.name == NAME
    assert inspect(expired).expired
    await session.commit()
    assert set(await session.scalars(select(Parent.name))) == {NAME}


async def test_what_waits_at_the_end_is_written(session: KwikAsyncSession, parents: tuple[Parent, Parent]) -> None:
    """And what waited before the block is not undone with it."""
    first, second = parents
    first.name = CHANGED
    with pytest.raises(RefusedError):
        async with savepoint(session):
            raise RefusedError
    async with savepoint(session):
        second.name = CHANGED

    assert first.name == CHANGED
    assert not session.dirty
