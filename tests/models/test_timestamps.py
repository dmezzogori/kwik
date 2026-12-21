"""Modification timestamps come from the application clock in naive UTC; the base class supports async attributes."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import event, inspect, select, text, update
from sqlalchemy.ext.asyncio import AsyncAttrs

from kwik.models import Base, Role
from kwik.models.mixins import naive_utc_now
from tests.shared import marker_name

if TYPE_CHECKING:
    from sqlalchemy.engine import Connection
    from sqlalchemy.engine.interfaces import DBAPICursor, ExecutionContext
    from sqlalchemy.orm import Session

    from kwik.models import User

ONE_SECOND = 1
BULK_ROW_COUNT = 3


def _add_role(session: Session, admin_user: User) -> Role:
    """Flush a new marker role."""
    role = Role(name=marker_name(), is_active=True, creator_user_id=admin_user.id)
    session.add(role)
    session.flush()
    return role


def test_naive_utc_now_is_naive_and_utc() -> None:
    """The clock returns a timestamp without a time zone that matches the current UTC time."""
    before = datetime.now(UTC).replace(tzinfo=None)
    value = naive_utc_now()
    after = datetime.now(UTC).replace(tzinfo=None)

    assert value.tzinfo is None
    assert before <= value <= after


def test_column_has_python_side_update_only() -> None:
    """`last_modification_time` is set from Python on update and not by the server."""
    column = Role.__table__.c.last_modification_time

    assert column.onupdate is not None
    assert column.server_onupdate is None


def test_onupdate_naive_utc_equal_after_reload(session: Session, admin_user: User) -> None:
    """The value known in memory after a flush equals the stored value and is the current UTC time."""
    role = _add_role(session, admin_user)
    role.name = marker_name()
    session.flush()
    in_memory = role.last_modification_time
    assert in_memory is not None

    session.refresh(role)

    assert in_memory.tzinfo is None
    assert in_memory == role.last_modification_time
    db_now = session.scalar(text("select clock_timestamp() at time zone 'UTC'"))
    assert abs((db_now - in_memory).total_seconds()) < ONE_SECOND


def test_modification_time_is_loaded_after_flush(session: Session, admin_user: User) -> None:
    """The flush leaves the new value in memory, so reading it needs no query (an async session cannot lazy-load)."""
    role = _add_role(session, admin_user)
    role.name = marker_name()
    session.flush()

    assert "last_modification_time" not in inspect(role).unloaded


def test_bulk_update_stays_batched(session: Session, admin_user: User) -> None:
    """A bulk update by primary key is still one batched statement and stamps every row."""
    roles = [_add_role(session, admin_user) for _ in range(BULK_ROW_COUNT)]
    parameters = [{"id": role.id, "name": marker_name()} for role in roles]
    executions: list[tuple[str, bool]] = []

    def record(
        _connection: Connection,
        _cursor: DBAPICursor,
        statement: str,
        _parameters: object,
        _context: ExecutionContext | None,
        executemany: bool,  # noqa: FBT001
    ) -> None:
        executions.append((statement, executemany))

    bind = session.get_bind()
    event.listen(bind, "before_cursor_execute", record)
    try:
        session.execute(update(Role), parameters)
    finally:
        event.remove(bind, "before_cursor_execute", record)

    updates = [(statement, executemany) for statement, executemany in executions if statement.startswith("UPDATE")]
    assert len(updates) == 1
    assert updates[0][1] is True
    stamps = session.scalars(select(Role.last_modification_time).where(Role.id.in_([role.id for role in roles]))).all()
    assert len(stamps) == BULK_ROW_COUNT
    assert all(stamp is not None for stamp in stamps)


def test_base_has_async_attrs() -> None:
    """Every model supports `awaitable_attrs` through `AsyncAttrs`."""
    assert issubclass(Base, AsyncAttrs)
    assert issubclass(Role, AsyncAttrs)
