"""
Bring the objects a test's session holds up to date after a request.

The application writes through sessions of its own, so the objects the test loaded before a request do not show what the
request changed. `refresh_held_objects` reads them again in place. Its statements carry the execution option
``kwik_refresh``: `is_refresh` recognises them, so that a test or a listener that counts statements can leave them out.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import event, inspect, select, tuple_

if TYPE_CHECKING:
    from sqlalchemy.engine import ExecutionContext
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.orm import Mapper, ORMExecuteState

# The execution option of the statements that refresh the objects a session holds.
REFRESH_OPTION = "kwik_refresh"

_ORM_EXECUTE = "do_orm_execute"


def is_refresh(context: ExecutionContext | None) -> bool:
    """
    Return whether the statement of `context` refreshes the objects a test holds, and is not the application's.

    `context` is what SQLAlchemy passes to a ``before_cursor_execute`` listener.
    """
    return context is not None and bool(context.execution_options.get(REFRESH_OPTION, False))


async def refresh_held_objects(session: AsyncSession) -> None:
    """
    Read every object `session` holds again, in place, with one statement per mapped class.

    Changes that are not flushed yet are flushed first, so none is lost. Then:

    - The columns of each object are current.
    - A relationship or deferred column that was loaded is unloaded, and must be loaded again before it is read. A
      relationship that the mapping itself loads eagerly is loaded again, by statements of its own.
    - An object whose row the statement does not find leaves the session: its primary key stays readable, and any other
      attribute raises when read.

    A class without objects in the session gets no statement.
    """
    await session.flush()
    held: dict[Mapper[Any], list[object]] = {}
    for instance in session.identity_map.values():
        held.setdefault(inspect(instance).mapper, []).append(instance)
    if not held:
        return
    # Eager loaders send statements of their own, and not all of them take the options over.
    event.listen(session.sync_session, _ORM_EXECUTE, _mark_as_refresh)
    try:
        for mapper, instances in held.items():
            await _refresh_instances(session, mapper, instances)
    finally:
        event.remove(session.sync_session, _ORM_EXECUTE, _mark_as_refresh)


def _mark_as_refresh(state: ORMExecuteState) -> None:
    """Give the statement the option of the refresh statements."""
    state.update_execution_options(**{REFRESH_OPTION: True})


async def _refresh_instances(session: AsyncSession, mapper: Mapper[Any], instances: list[object]) -> None:
    """Read `instances`, all of the class of `mapper`, again, and drop those without a row from the session."""
    key = [getattr(mapper.class_, mapper.get_property_by_column(column).key) for column in mapper.primary_key]
    identities = [inspect(instance).identity for instance in instances]
    matches = tuple_(*key).in_(identities) if len(key) > 1 else key[0].in_([value for (value,) in identities])
    statement = select(mapper.class_).where(matches).execution_options(populate_existing=True, kwik_refresh=True)
    # `unique`: a relationship the mapping loads with a join repeats its parent's row.
    found = {id(instance) for instance in (await session.scalars(statement)).unique()}
    for instance in instances:
        if id(instance) not in found:
            _drop(session, mapper, instance)


def _drop(session: AsyncSession, mapper: Mapper[Any], instance: object) -> None:
    """Expire all but the primary key of `instance` and take it out of the session."""
    # A table joined for inheritance has a primary key of its own, which may be mapped under another name.
    key = {column for table in mapper.tables for column in table.primary_key} | set(mapper.primary_key)
    columns = [attribute.key for attribute in mapper.column_attrs if key.isdisjoint(attribute.columns)]
    # The relationships go first: `expunge` would follow the loaded ones to objects that still have their row.
    session.expire(instance, [*columns, *mapper.relationships.keys()])
    session.expunge(instance)


__all__ = ["REFRESH_OPTION", "is_refresh", "refresh_held_objects"]
