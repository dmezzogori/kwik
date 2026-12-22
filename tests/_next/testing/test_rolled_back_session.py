"""Tests for the rolled-back session used by the ``session`` fixture."""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, OperationalError

from kwik._next.testing.fixtures.transactions import joined_session, rolled_back_session
from kwik.models import Permission

if TYPE_CHECKING:
    from contextlib import AbstractAsyncContextManager

    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

    from kwik.models import User


def _unique_name() -> str:
    return f"rolled-back-{uuid4()}"


def _permission(admin_user: User, name: str | None = None) -> Permission:
    """Build a permission with a unique name and the audit column the table requires."""
    return Permission(name=name or _unique_name(), creator_user_id=admin_user.id)


async def _exists(session: AsyncSession, name: str) -> bool:
    return await session.scalar(select(Permission.id).where(Permission.name == name)) is not None


async def _exists_outside(engine: AsyncEngine, name: str) -> bool:
    """Check ``name`` through a fresh connection, which only sees committed data."""
    async with engine.connect() as connection:
        return (await connection.execute(select(Permission.id).where(Permission.name == name))).first() is not None


class TestRolledBackSession:
    """The session behaves like a normal one but never persists anything."""

    async def test_commit_then_rollback_keeps_committed_part(self, engine: AsyncEngine, admin_user: User) -> None:
        """A rollback only discards work done since the last commit."""
        kept, discarded = _unique_name(), _unique_name()
        async with rolled_back_session(engine) as session:
            session.add(_permission(admin_user, kept))
            await session.commit()
            session.add(_permission(admin_user, discarded))
            await session.flush()
            await session.rollback()

            assert await _exists(session, kept)
            assert not await _exists(session, discarded)

    async def test_rollback_then_commit_persists_nothing(self, engine: AsyncEngine, admin_user: User) -> None:
        """A commit after a rollback must not leak anything past the block."""
        first, second = _unique_name(), _unique_name()
        async with rolled_back_session(engine) as session:
            session.add(_permission(admin_user, first))
            await session.flush()
            await session.rollback()
            session.add(_permission(admin_user, second))
            await session.commit()

        assert not await _exists_outside(engine, first)
        assert not await _exists_outside(engine, second)

    async def test_integrity_error_rollback_then_commit_persists_nothing(
        self, engine: AsyncEngine, admin_user: User
    ) -> None:
        """Recovering from an IntegrityError with rollback keeps the session isolated."""
        first, second = _unique_name(), _unique_name()
        async with rolled_back_session(engine) as session:
            session.add(_permission(admin_user, first))
            await session.commit()

            # Permission names are not unique, so violate the NOT NULL constraint on the name instead.
            session.add(Permission(creator_user_id=admin_user.id))
            with pytest.raises(IntegrityError):
                await session.flush()
            await session.rollback()

            session.add(_permission(admin_user, second))
            await session.commit()

            assert await _exists(session, first)
            assert await _exists(session, second)

        assert not await _exists_outside(engine, first)
        assert not await _exists_outside(engine, second)

    async def test_teardown_leaves_database_unchanged(self, engine: AsyncEngine, admin_user: User) -> None:
        """Everything committed inside the block is gone once it exits."""
        first, second = _unique_name(), _unique_name()
        async with rolled_back_session(engine) as session:
            session.add_all([_permission(admin_user, first), _permission(admin_user, second)])
            await session.commit()

            assert await _exists(session, first)
            assert await _exists(session, second)

        assert not await _exists_outside(engine, first)
        assert not await _exists_outside(engine, second)

    async def test_app_begin_nested_rollback_keeps_outer_work(self, engine: AsyncEngine, admin_user: User) -> None:
        """Application code using begin_nested() only rolls back its own savepoint."""
        kept, pending, discarded = _unique_name(), _unique_name(), _unique_name()
        async with rolled_back_session(engine) as session:
            session.add(_permission(admin_user, kept))
            await session.commit()
            session.add(_permission(admin_user, pending))
            await session.flush()

            async with session.begin_nested() as nested:
                session.add(_permission(admin_user, discarded))
                await session.flush()
                await nested.rollback()

            assert await _exists(session, kept)
            assert await _exists(session, pending)
            assert not await _exists(session, discarded)

    @pytest.mark.filterwarnings("ignore:nested transaction already deassociated")
    async def test_the_block_ends_when_other_sessions_broke_the_savepoints(
        self, engine: AsyncEngine, admin_user: User
    ) -> None:
        """
        Two sessions of the application that end in the wrong order leave the connection with a savepoint it lost.

        Their error is the only one: the end of the block rolls back everything and needs no savepoint.
        """
        name = _unique_name()
        async with rolled_back_session(engine) as session:
            session.add(_permission(admin_user, name))
            await session.flush()
            arguments = {"bind": session.bind, "join_transaction_mode": "create_savepoint"}
            async with type(session)(**arguments) as older, type(session)(**arguments) as younger:
                assert await _exists(older, name)
                assert await _exists(younger, name)
                await older.commit()
                with pytest.raises(OperationalError, match=r"savepoint .* does not exist"):
                    await younger.commit()

        assert not session.in_transaction()
        assert not await _exists_outside(engine, name)

    async def test_the_block_ends_while_a_sibling_is_in_a_transaction(
        self, engine: AsyncEngine, admin_user: User
    ) -> None:
        """What fails the test is the only error: after the rollback of everything the sibling has nothing to lose."""
        name = _unique_name()

        async def fail_with_an_open_sibling(sibling_block: list[AbstractAsyncContextManager[AsyncSession]]) -> None:
            async with rolled_back_session(engine) as session:
                session.add(_permission(admin_user, name))
                await session.flush()
                sibling_block.append(joined_session(session))
                assert await _exists(await sibling_block[0].__aenter__(), name)
                raise ZeroDivisionError

        opened: list[AbstractAsyncContextManager[AsyncSession]] = []
        with pytest.raises(ZeroDivisionError):
            await fail_with_an_open_sibling(opened)

        await opened[0].__aexit__(None, None, None)
        assert not await _exists_outside(engine, name)
