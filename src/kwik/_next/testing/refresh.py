"""
Bring the objects a test's session holds up to date after a request.

The application writes through sessions of its own, so the objects the test loaded before a request do not show what the
request changed. `refresh_held_objects` reads them again in place. Its statements carry the execution option
``kwik_refresh``: `is_refresh` recognises them, so that a test or a listener that counts statements can leave them out.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import event, inspect, select, tuple_
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.orm.attributes import set_committed_value

if TYPE_CHECKING:
    from collections.abc import Iterable

    from sqlalchemy.engine import ExecutionContext
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.orm import Mapper, ORMExecuteState

# The execution option of the statements that refresh the objects a session holds.
REFRESH_OPTION = "kwik_refresh"

_ORM_EXECUTE = "do_orm_execute"
# The values of `relationship(lazy=...)` with which every load of an object loads the relationship too.
_EAGER = frozenset({"joined", False, "selectin", "subquery", "immediate"})
# What SQLAlchemy puts into the strategy key of an attribute made with `query_expression()`.
_QUERY_EXPRESSION = ("query_expression", True)


def is_refresh(context: ExecutionContext | None) -> bool:
    """
    Return whether the statement of `context` refreshes the objects a test holds, and is not the application's.

    `context` is what SQLAlchemy passes to a ``before_cursor_execute`` listener.
    """
    return context is not None and bool(context.execution_options.get(REFRESH_OPTION, False))


async def refresh_held_objects(session: AsyncSession) -> None:
    """
    Read every object `session` holds again, in place, with one statement per mapped class.

    Changes that are not flushed yet are flushed first, so none that the session knows of is lost. It does not know of
    a change inside a plain JSON value (one without ``MutableDict`` or the like): that is overwritten. Then:

    - The columns of each object are current.
    - A relationship or deferred column that was loaded is unloaded, and must be loaded again before it is read. A
      relationship that the mapping itself loads eagerly is loaded again, by statements of its own.
    - A ``query_expression()`` attribute is expired: its value came with an option of a query, so it reads None until
      such a query loads the object again.
    - An object the statement does not find is read by a statement of its own. A filter that the application adds to
      its queries, such as one for soft deletes, may hide a row that exists, and that object is current too. Without a
      row it leaves the session: its primary key stays readable, and any other attribute raises when read.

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
    key = [getattr(mapper.class_, name) for name in _key_names(mapper)]
    identities = [inspect(instance).identity for instance in instances]
    matches = tuple_(*key).in_(identities) if len(key) > 1 else key[0].in_([value for (value,) in identities])
    statement = select(mapper.class_).where(matches).execution_options(populate_existing=True, kwik_refresh=True)
    # `unique`: a relationship the mapping loads with a join repeats its parent's row.
    found = {id(instance) for instance in (await session.scalars(statement)).unique()}
    query_expressions = [
        attribute.key for attribute in mapper.column_attrs if _QUERY_EXPRESSION in attribute.strategy_key
    ]
    for instance in instances:
        if id(instance) in found:
            _expire(session, instance, query_expressions)
        else:
            await _refresh_or_drop(session, mapper, instance)


async def _refresh_or_drop(session: AsyncSession, mapper: Mapper[Any], instance: object) -> None:
    """Read `instance`, which a query did not find, by its key alone, or take it out of the session without a row."""
    # A table joined for inheritance has a primary key of its own, which may be mapped under another name.
    key = {column for table in mapper.tables for column in table.primary_key} | set(mapper.primary_key)
    loaded = [
        attribute.key
        for attribute in mapper.column_attrs
        if not (attribute.deferred or _QUERY_EXPRESSION in attribute.strategy_key) and key.isdisjoint(attribute.columns)
    ]
    loaded += [name for name, relationship in mapper.relationships.items() if relationship.lazy in _EAGER]
    kept = {attribute.key for attribute in mapper.column_attrs if not key.isdisjoint(attribute.columns)}
    # All relationships go first: `refresh` and `expunge` would follow the loaded ones to objects of their own.
    _expire(session, instance, {*mapper.column_attrs.keys(), *mapper.relationships.keys()} - kept)
    identity = inspect(instance).identity
    try:
        # A column load, which filters for queries leave alone. It names what the mapping loads: without names it would
        # also load what the query that loaded the object did, and expire the key.
        await session.refresh(instance, loaded or _key_names(mapper))
    except InvalidRequestError:
        # Only a class that has nothing but its key was read, and expired, by that key.
        for name, value in zip(_key_names(mapper), identity, strict=True):
            set_committed_value(instance, name, value)
        session.expunge(instance)


def _key_names(mapper: Mapper[Any]) -> list[str]:
    """Return the names of the attributes that hold the primary key, in its order."""
    return [mapper.get_property_by_column(column).key for column in mapper.primary_key]


def _expire(session: AsyncSession, instance: object, names: Iterable[str]) -> None:
    """Expire the attributes `names` of `instance`; no names mean none, not all as for `Session.expire`."""
    names = list(names)
    if names:
        session.expire(instance, names)


__all__ = ["REFRESH_OPTION", "is_refresh", "refresh_held_objects"]
