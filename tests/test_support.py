"""Tests for the helpers and fixtures of the 2.0 test suite's support module."""

import asyncio
from typing import TYPE_CHECKING

from sqlalchemy import select

from tests.app_models import User
from tests.support import forwarding

if TYPE_CHECKING:
    from collections.abc import Callable

    from kwik.database import KwikAsyncSession
    from kwik.settings import BaseKwikSettings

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


async def test_the_forwarder_counts_the_clients_of_a_database_only(settings: BaseKwikSettings) -> None:
    """A program of the computer that looks at each new port, as for web servers, is none, and is sent away."""
    async with forwarding(settings) as forwarder:
        reader, writer = await asyncio.open_connection("127.0.0.1", await forwarder.start())
        writer.write(b"GET / HTTP/1.1\r\nHost: localhost\r\n\r\n")
        assert await reader.read() == b""
        writer.close()
    assert forwarder.connections == 0
