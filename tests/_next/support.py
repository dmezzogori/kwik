"""
Helpers and fixtures of the 2.0 test suite that its root conftest star-imports.

The lazy-raise emulation: in 2.0 a relationship that a query did not load raises when read, instead of emitting a
query of its own, which an async session cannot do. Until the models declare it, the suite emulates it on the test
databases: `lazy_raise_listener` adds `raiseload("*")` to every top-level ORM select, and `joinedload(ApiKey.user)`
to a select of whole `ApiKey` rows, since that relationship stays joined in 2.0. The autouse `kwik_lazy_raise` fixture
installs the listener on every session, and it acts only on sessions bound to a database whose port is in
`_TEST_DATABASE_PORTS`, which the database fixtures fill.

`inactive_user` is a deactivated user, added to the test's session by `user_factory`.

`count_statements` counts the statements a test sends to the database through the `session` fixture's connection,
leaving out the refresh statements (see `is_refresh`) and SAVEPOINT control.

`running` runs an application's lifespan around a block.

Known gaps: an object reloaded by `session.refresh(obj)` without attribute names keeps the loaders its mapping
declares, since a refresh is a column load the listener leaves alone; relationship reads inside `run_sync` are not
held to the 2.0 behaviour; after `commit()` on a session with `expire_on_commit=True`, the expired objects reload
through column loads, so their relationships lazy-load again; and an object added and flushed in the session but never
loaded by a select lazy-loads its relationships.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import UnboundExecutionError
from sqlalchemy.orm import Session, joinedload, raiseload

from kwik._next.testing.fixtures.core_fixtures import _ADMIN_EMAIL, _TEST_DATABASE_PORTS
from kwik._next.testing.lifespan import LifespanTask
from kwik.models import ApiKey, User

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Generator

    from fastapi import FastAPI
    from sqlalchemy.engine import Connection, ExecutionContext
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.orm import ORMExecuteState

    from kwik._next.testing.fixtures.factories import UserFactory
    from kwik.database import KwikAsyncSession

__all__ = ["count_statements", "inactive_user", "kwik_lazy_raise"]

_ORM_EXECUTE = "do_orm_execute"
_BEFORE_CURSOR_EXECUTE = "before_cursor_execute"
# The execution option that marks the statements reloading the objects a test holds after a request.
REFRESH_OPTION = "kwik_refresh"
# Transaction control the rolled-back `session` emits on its own, lazily and around each commit; not counted.
_TRANSACTION_CONTROL_PREFIXES = ("SAVEPOINT", "RELEASE SAVEPOINT", "ROLLBACK TO SAVEPOINT")
INACTIVE_EMAIL = "inactive-user@example.com"
INACTIVE_PASSWORD = "inactivepassword123"


@asynccontextmanager
async def running(app: FastAPI) -> AsyncGenerator[None, None]:
    """Run the lifespan of `app`, in a task of its own, around the block."""
    lifespan = LifespanTask(app)
    await lifespan.start()
    try:
        yield
    finally:
        await lifespan.stop()


async def admin_id(session: AsyncSession) -> int:
    """Return the id of the seeded admin user."""
    return (await session.scalars(select(User.id).where(User.email == _ADMIN_EMAIL))).one()


def lazy_raise_listener(orm_execute_state: ORMExecuteState) -> None:
    """Make the relationships a top-level ORM select does not load raise when read, except `ApiKey.user`."""
    if not (
        orm_execute_state.is_orm_statement
        and orm_execute_state.is_select
        and not orm_execute_state.is_column_load
        and not orm_execute_state.is_relationship_load
    ):
        return
    statement = orm_execute_state.statement
    options = [raiseload("*")]
    descriptions = getattr(statement, "column_descriptions", ())
    if any(description.get("expr") is ApiKey for description in descriptions):
        options.append(joinedload(ApiKey.user))
    orm_execute_state.statement = statement.options(*options)


def _on_test_database(orm_execute_state: ORMExecuteState) -> bool:
    """Return whether the statement runs on one of the test databases."""
    if not _TEST_DATABASE_PORTS:
        return False
    try:
        bind = orm_execute_state.session.get_bind(**orm_execute_state.bind_arguments)
    except UnboundExecutionError:
        return False
    return bind.engine.url.port in _TEST_DATABASE_PORTS


def _lazy_raise_on_test_databases(orm_execute_state: ORMExecuteState) -> None:
    """Apply `lazy_raise_listener` to the statements that run on the test databases."""
    if _on_test_database(orm_execute_state):
        lazy_raise_listener(orm_execute_state)


@pytest.fixture(scope="session", autouse=True)
def kwik_lazy_raise() -> Generator[None, None, None]:
    """Emulate the 2.0 lazy-raise relationships on every session bound to a test database, for the whole run."""
    event.listen(Session, _ORM_EXECUTE, _lazy_raise_on_test_databases)
    try:
        yield
    finally:
        event.remove(Session, _ORM_EXECUTE, _lazy_raise_on_test_databases)


def is_refresh(context: ExecutionContext | None) -> bool:
    """Return whether the statement of `context` is a refresh statement, run with the `kwik_refresh` option."""
    return context is not None and bool(context.execution_options.get(REFRESH_OPTION, False))


@pytest.fixture
def count_statements(session: KwikAsyncSession) -> Generator[Callable[[], int], None, None]:
    """
    Return a callable giving the number of statements sent on the connection of `session` since the fixture started.

    Refresh statements and SAVEPOINT control are left out. The application's sessions that `bind_app_sessions` puts
    on the same connection are counted too.
    """
    connection = session.bind.sync_connection
    statements: list[str] = []

    def capture(
        _connection: Connection,
        _cursor: object,
        statement: str,
        _parameters: object,
        context: ExecutionContext | None,
        _executemany: bool,  # noqa: FBT001
    ) -> None:
        if not (is_refresh(context) or statement.lstrip().upper().startswith(_TRANSACTION_CONTROL_PREFIXES)):
            statements.append(statement)

    event.listen(connection, _BEFORE_CURSOR_EXECUTE, capture)
    try:
        yield lambda: len(statements)
    finally:
        event.remove(connection, _BEFORE_CURSOR_EXECUTE, capture)


@pytest.fixture
async def inactive_user(user_factory: UserFactory) -> User:
    """Return a deactivated user, flushed in the test's session, with a password of its own."""
    return await user_factory(
        name="inactive",
        email=INACTIVE_EMAIL,
        password=INACTIVE_PASSWORD,
        is_active=False,
    )
