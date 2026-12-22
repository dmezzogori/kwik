"""Query-counting helpers for asserting database access patterns in tests."""

from __future__ import annotations

from contextlib import contextmanager
from typing import TYPE_CHECKING

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine

from kwik._next.testing.refresh import is_refresh

if TYPE_CHECKING:
    from collections.abc import Generator

    from sqlalchemy.engine import Connection, Engine, ExecutionContext
    from sqlalchemy.ext.asyncio import AsyncSession

_TRANSACTION_CONTROL_PREFIXES = ("SAVEPOINT", "RELEASE SAVEPOINT", "ROLLBACK TO SAVEPOINT")


@contextmanager
def captured_statements(bind: Connection | Engine) -> Generator[list[str], None, None]:
    """
    Yield the live list of the statements sent to `bind` while the block runs.

    Those that are no queries of the application are left out: SAVEPOINT control, and the refresh statements.
    """
    statements: list[str] = []

    def _capture(
        _connection: Connection,
        _cursor: object,
        statement: str,
        _parameters: object,
        context: ExecutionContext | None,
        _executemany: bool,  # noqa: FBT001
    ) -> None:
        if not (is_refresh(context) or statement.lstrip().upper().startswith(_TRANSACTION_CONTROL_PREFIXES)):
            statements.append(statement)

    event.listen(bind, "before_cursor_execute", _capture)
    try:
        yield statements
    finally:
        event.remove(bind, "before_cursor_execute", _capture)


@contextmanager
def assert_max_queries(target: AsyncSession | AsyncEngine, max_queries: int) -> Generator[list[str], None, None]:
    """
    Assert that the code in the block executes at most ``max_queries`` SQL statements.

    For a session, every statement sent to its bind is captured while the block runs: for the test's ``session``, whose
    bind is one connection, those of the application's sessions on that connection included. For an engine, the
    statements of all its connections are captured. On exit ``AssertionError`` is raised when the count exceeds the
    limit, listing the captured statements to make N+1 regressions easy to diagnose.

    Two kinds of statement are not application queries and are left out: SAVEPOINT control (``SAVEPOINT``,
    ``RELEASE SAVEPOINT``, ``ROLLBACK TO SAVEPOINT``), which the rolled-back ``session`` fixture emits lazily and after
    each commit, and the statements with which the client refreshes the objects a test holds after a request.

    Args:
        target: The session whose bind, or the engine whose connections, should be instrumented.
        max_queries: Maximum number of SQL statements the block may execute.

    Yields:
        The live list of captured SQL statements (useful for further inspection).

    Raises:
        AssertionError: If more than ``max_queries`` statements were executed.

    Example:
        with assert_max_queries(session, 3):
            await crud_resources.get_multi(context=context)

    """
    bind = target.sync_engine if isinstance(target, AsyncEngine) else target.get_bind()
    with captured_statements(bind) as statements:
        yield statements

    if len(statements) > max_queries:
        formatted = "\n".join(f"  {i}. {stmt}" for i, stmt in enumerate(statements, 1))
        msg = f"Expected at most {max_queries} queries, but {len(statements)} queries were executed:\n{formatted}"
        raise AssertionError(msg)


__all__ = ["assert_max_queries", "captured_statements"]
