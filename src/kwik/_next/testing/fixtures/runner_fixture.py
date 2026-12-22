"""
The `task_runner` fixture of the kwik testing plugin, for code that uses `kwik.runner.AsyncRunner`.

Example usage:
    async def test_archive(session, task_runner):
        session.add(shelf)
        await session.flush()
        await _archive(shelf.id)
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from kwik._next.testing.fixtures.transactions import joined_session_factory
from kwik.runner import _transaction_override

if TYPE_CHECKING:
    from collections.abc import Generator

    from kwik.database import KwikAsyncSession


@pytest.fixture
def task_runner(session: KwikAsyncSession) -> Generator[None, None, None]:
    """
    Put the transactions of every `AsyncRunner` on the connection of `session` for the test.

    The body of a task then sees what the test flushed, whether an async test awaits it or a sync test starts it with
    `run`; the test sees what the task commits, and all of it is rolled back after the test. The task has sessions of
    its own, so the test refreshes an object it holds to read what the task changed.
    """
    token = _transaction_override.set(joined_session_factory(session))
    try:
        yield
    finally:
        _transaction_override.reset(token)
