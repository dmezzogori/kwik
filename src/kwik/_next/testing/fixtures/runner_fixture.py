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

from kwik._next.testing.connection_guard import guard_task, has_lost_commit
from kwik._next.testing.fixtures.transactions import joined_session_factory
from kwik.runner import _override_transactions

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

    One connection for everything differs from production, where each `transaction` block has its own:

    - A block that begins while another one is open, in the same task or in another one, as under ``asyncio.gather``, is
      inside that one. It sees the rows that the outer one has not committed yet.
    - What an older block writes while a younger one is open is inside the younger one, too. So a block that is rolled
      back, or ends without a commit, discards what the others wrote while it was open, also when they commit. In
      production that is kept, so the test then fails at its end, although the ``after_commit`` callbacks have run. To
      test such blocks, commit for real: call `run` in a sync test without this fixture, with a runner whose settings
      name the test database.
    - Only writes count for that. A query counts as a read, also one with side effects, such as a ``select()`` of what
      an ``insert()`` in a CTE returns: the test does not fail when they are lost. SQL given as text counts as a write
      unless it begins with ``SELECT``. A statement on ``await session.connection()`` is taken for one of the session
      that the same task used last.
    - When the outer one ends first, as it can in several tasks, the end of the inner one fails because its savepoint
      does not exist any more, and `session` cannot be used afterwards.
    - A block fails the test when it uses the connection while a sibling session is in a transaction, or while a
      request runs that it is not part of.
    - A request that is sent while a block is in a transaction fails the test too, also when the task itself calls the
      API of the application inside its block. What `session` or its sibling commits then is not checked: it is lost
      when the block fails.
    - A statement that is cancelled takes the connection with it, and `session` cannot be used afterwards.
    - A thread that the test starts without its context, as ``threading.Thread`` does, does not see the fixture. There
      `transaction` raises ``RuntimeError``, since it would commit for real.
    """
    make_session = joined_session_factory(session, needed_by="task_runner")

    def make_guarded_session() -> KwikAsyncSession:
        task_session = make_session()
        guard_task(session, task_session)
        return task_session

    with _override_transactions(make_guarded_session):
        yield
    if has_lost_commit(session):
        pytest.fail(
            "a transaction block of task_runner was rolled back with what another one had written while it was open, "
            "and that one has committed. In production its writes are kept, since each block has a connection of its "
            "own. The docstring of task_runner says how to test such blocks",
            pytrace=False,
        )
