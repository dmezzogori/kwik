"""
Helpers and fixtures of the 2.0 test suite that its root conftest star-imports.

The lazy-raise emulation: in 2.0 a relationship that a query did not load raises when read, instead of emitting a
query of its own, which an async session cannot do. Until the models declare it, the suite emulates it on the test
databases: `lazy_raise_listener` adds `raiseload("*")` to every top-level ORM select, and `joinedload(ApiKey.user)`
to a select of whole `ApiKey` rows, since that relationship stays joined in 2.0. The autouse `kwik_lazy_raise` fixture
installs the listener on every session, and it acts only on sessions bound to a database whose port is in
`_TEST_DATABASE_PORTS`, which the database fixtures fill.

Known gaps: an object reloaded by `session.refresh(obj)` without attribute names keeps the loaders its mapping
declares, since a refresh is a column load the listener leaves alone; relationship reads inside `run_sync` are not
held to the 2.0 behaviour; after `commit()` on a session with `expire_on_commit=True`, the expired objects reload
through column loads, so their relationships lazy-load again; and an object added and flushed in the session but never
loaded by a select lazy-loads its relationships.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import UnboundExecutionError
from sqlalchemy.orm import Session, joinedload, raiseload

from kwik._next.testing.fixtures.core_fixtures import _TEST_DATABASE_PORTS
from kwik.models import ApiKey, User
from kwik.settings import BaseKwikSettings

if TYPE_CHECKING:
    from collections.abc import Generator

    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.orm import ORMExecuteState

__all__ = ["kwik_lazy_raise"]

_ORM_EXECUTE = "do_orm_execute"
# The email of the seeded admin user, unless the environment changes it.
_ADMIN_EMAIL = BaseKwikSettings.model_fields["FIRST_SUPERUSER"].default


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
