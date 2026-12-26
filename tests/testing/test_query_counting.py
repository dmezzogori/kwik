"""Tests for the assert_max_queries testing helper."""

from __future__ import annotations

from contextlib import contextmanager
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import event, select, text

import kwik.testing
from kwik.models import User
from kwik.testing import assert_max_queries, captured_statements
from kwik.testing.connection_guard import is_in_application
from kwik.testing.refresh import refresh_held_objects
from tests.testing.role_app import ROLES_PATH

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from sqlalchemy import Connection
    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

    from kwik.applications import Kwik
    from kwik.database import KwikAsyncSession
    from kwik.models import Role
    from kwik.testing.client import KwikClient

NO_QUERIES = 0
ONE_QUERY = 1


@pytest.fixture(scope="session")
def kwik_app(role_app: Kwik) -> Kwik:
    """Send the requests to the application with endpoints on roles."""
    return role_app


class TestAssertMaxQueries:
    """Test cases for the assert_max_queries context manager."""

    async def test_passes_when_query_count_is_within_limit(self, session: KwikAsyncSession) -> None:
        """No error is raised when the executed query count is at or below the limit."""
        with assert_max_queries(session, 2):
            await session.execute(text("SELECT 1"))
            await session.execute(text("SELECT 2"))

    async def test_fails_when_query_count_exceeds_limit(self, session: KwikAsyncSession) -> None:
        """An AssertionError is raised when more queries than allowed are executed."""

        async def _run_two_queries() -> None:
            with assert_max_queries(session, 1):
                await session.execute(text("SELECT 1"))
                await session.execute(text("SELECT 2"))

        with pytest.raises(AssertionError, match="2 queries"):
            await _run_two_queries()

    async def test_failure_message_includes_captured_statements(self, session: KwikAsyncSession) -> None:
        """The AssertionError message lists the SQL statements that were executed."""

        async def _run_one_query() -> None:
            with assert_max_queries(session, 0):
                await session.execute(text("SELECT 42"))

        with pytest.raises(AssertionError, match="SELECT 42"):
            await _run_one_query()

    async def test_exposes_captured_statements(self, session: KwikAsyncSession) -> None:
        """The context manager yields the list of captured SQL statements."""
        with assert_max_queries(session, 5) as statements:
            await session.execute(text("SELECT 1"))

        assert len(statements) == 1
        assert "SELECT 1" in statements[0]

    async def test_stops_capturing_after_exit(self, session: KwikAsyncSession) -> None:
        """Statements executed after the context exits are not captured."""
        with assert_max_queries(session, 5) as statements:
            await session.execute(text("SELECT 1"))

        await session.execute(text("SELECT 2"))
        assert len(statements) == 1

    async def test_ignores_savepoint_statements_around_commit(self, session: KwikAsyncSession) -> None:
        """The SAVEPOINT a statement opens and the RELEASE SAVEPOINT of ``commit()`` are not counted."""
        with _all_statements(session) as emitted, assert_max_queries(session, 2) as statements:
            await session.execute(text("SELECT 1"))
            await session.commit()
            await session.execute(text("SELECT 2"))

        assert _starting_with(emitted, "SAVEPOINT")
        assert _starting_with(emitted, "RELEASE SAVEPOINT")
        assert statements == ["SELECT 1", "SELECT 2"]

    async def test_ignores_rollback_to_savepoint_after_flush(self, session: KwikAsyncSession) -> None:
        """The ROLLBACK TO SAVEPOINT that ``rollback()`` emits after a flush is not counted."""
        with _all_statements(session) as emitted, assert_max_queries(session, 2) as statements:
            await session.execute(text("SELECT 1"))
            await session.flush()
            await session.rollback()
            await session.execute(text("SELECT 2"))

        assert _starting_with(emitted, "ROLLBACK TO SAVEPOINT")
        assert statements == ["SELECT 1", "SELECT 2"]

    async def test_ignores_refresh_statements(self, session: KwikAsyncSession) -> None:
        """The statements that refresh the objects the session holds are not the application's."""
        user = (await session.scalars(select(User).limit(1))).one()

        with _all_statements(session) as emitted, assert_max_queries(session, NO_QUERIES) as statements:
            await refresh_held_objects(session)

        assert user in session
        assert _starting_with(emitted, "SELECT")
        assert statements == []

    async def test_counts_the_application_statements_of_a_request(
        self, client: KwikClient, session: KwikAsyncSession, admin_role: Role
    ) -> None:
        """For the test's session, the statements of the application count, and the refresh after the request not."""
        with assert_max_queries(session, ONE_QUERY) as statements:
            await client.get(ROLES_PATH, params={"name": admin_role.name})

        assert len(statements) == ONE_QUERY
        assert "count(*)" in statements[0]

    async def test_a_session_is_counted_on_its_connection_only(
        self, session: KwikAsyncSession, engine: AsyncEngine
    ) -> None:
        """What another connection of the engine sends is not counted."""
        async with engine.connect() as other:
            with assert_max_queries(session, NO_QUERIES):
                await other.execute(text("SELECT 1"))

    async def test_an_engine_is_counted_on_every_connection(
        self, session: KwikAsyncSession, engine: AsyncEngine
    ) -> None:
        """What the connections of the engine send is counted, that of the test's session included."""
        with assert_max_queries(engine, 2) as statements:
            await session.execute(text("SELECT 1"))
            async with engine.connect() as other:
                await other.execute(text("SELECT 2"))

        assert statements == ["SELECT 1", "SELECT 2"]


@contextmanager
def _all_statements(session: KwikAsyncSession) -> Generator[list[str], None, None]:
    """Capture every statement sent to the session's bind, transaction control included."""
    emitted: list[str] = []
    bind = session.get_bind()

    def _capture(*args: object) -> None:
        emitted.append(str(args[2]))

    event.listen(bind, "before_cursor_execute", _capture)
    try:
        yield emitted
    finally:
        event.remove(bind, "before_cursor_execute", _capture)


def _starting_with(statements: list[str], prefix: str) -> list[str]:
    return [statement for statement in statements if statement.startswith(prefix)]


@pytest.mark.parametrize("target_of", [lambda session: session, lambda session: session.get_bind()])
async def test_the_statements_of_a_block_in_their_order(
    session: KwikAsyncSession, target_of: Callable[[KwikAsyncSession], AsyncSession | Connection]
) -> None:
    """A session is as good as its connection, and the list ends with the block."""
    with captured_statements(target_of(session)) as statements:
        await session.execute(text("SELECT 1"))
        async with session.begin_nested():
            await session.execute(text("SELECT 2"))
    await session.execute(text("SELECT 3"))

    assert statements == ["SELECT 1", "SELECT 2"]


async def test_the_statements_of_an_engine(engine: AsyncEngine) -> None:
    """Those of all its connections, for an async engine and for the one behind it."""
    for target in (engine, engine.sync_engine):
        with captured_statements(target) as statements:
            async with engine.connect() as connection:
                await connection.execute(text("SELECT 1"))

        assert statements == ["SELECT 1"]


def test_the_helpers_for_the_objects_and_the_code_of_a_test_are_exported() -> None:
    """Tests of applications use them, so they are where the handbook says."""
    assert kwik.testing.refresh_held_objects is refresh_held_objects
    assert kwik.testing.is_in_application is is_in_application
    assert not is_in_application()
