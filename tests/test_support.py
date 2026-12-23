"""Tests for the helpers and fixtures of the 2.0 test suite's support module."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import select

from kwik.models import User

if TYPE_CHECKING:
    from collections.abc import Callable

    from kwik.database import KwikAsyncSession

NO_STATEMENTS = 0
ONE_STATEMENT = 1


async def test_count_statements_leaves_out_refresh_and_savepoint_statements(
    session: KwikAsyncSession, count_statements: Callable[[], int]
) -> None:
    """The counter counts plain statements, not those run with `kwik_refresh` nor SAVEPOINT control."""
    before = count_statements()
    async with session.begin_nested():
        await session.execute(select(User.id).execution_options(kwik_refresh=True))
    assert count_statements() - before == NO_STATEMENTS

    await session.execute(select(User.id))
    assert count_statements() - before == ONE_STATEMENT


async def test_inactive_user_is_an_inactive_flushed_user(session: KwikAsyncSession, inactive_user: User) -> None:
    """`inactive_user` is a user of the test's session whose row says it is inactive."""
    assert inactive_user.is_active is False
    assert await session.scalar(select(User.is_active).where(User.id == inactive_user.id)) is False
