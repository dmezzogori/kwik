"""
Put the seeded users back to what they were, since all tests of a worker share them.

`admin_user` and `regular_user` are detached objects. A test changes one when it assigns to it, and also when an object
that refers to it is added to a session, which takes the user in: a request then reads it again without its roles, and
a rollback expires it. `put_back` gives the objects, and the roles and permissions loaded with them, their values back.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from sqlalchemy import inspect
from sqlalchemy.orm import make_transient, make_transient_to_detached
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.orm.collections import collection_adapter

if TYPE_CHECKING:
    from collections.abc import Generator, Iterable


@contextmanager
def put_back(users: Iterable[object]) -> Generator[None, None, None]:
    """
    Give each of `users`, and what is loaded through their relationships, the values of now back after the block.

    They are detached then, also when a session took them in and is still open. An object that is not detached now is
    left alone: an override may keep its user in a session of its own.
    """
    loaded: dict[int, tuple[object, dict[str, Any], dict[str, Any]]] = {}
    waiting = list(users)
    while waiting:
        instance = waiting.pop()
        state = inspect(instance, raiseerr=False)
        if state is None or not state.detached or id(instance) in loaded:
            continue
        columns = {name: state.dict[name] for name in state.mapper.column_attrs.keys() & state.dict.keys()}
        related = {}
        for name in state.mapper.relationships.keys() & state.dict.keys():
            value = state.dict[name]
            is_collection = value is not None and state.mapper.relationships[name].uselist
            related[name] = list(collection_adapter(value)) if is_collection else value
            waiting += related[name] if is_collection else [value]
        loaded[id(instance)] = instance, columns, related
    try:
        yield
    finally:
        for instance, columns, related in loaded.values():
            _restore(instance, columns, related)


def _restore(instance: object, columns: dict[str, Any], related: dict[str, Any]) -> None:
    """Make `instance` detached, with these values loaded and nothing else."""
    state = inspect(instance)
    # Takes it out of its session. It also forgets that the row was deleted.
    make_transient(instance)
    for name in (*state.mapper.column_attrs.keys(), *state.mapper.relationships.keys()):
        state.dict.pop(name, None)
    for name, value in columns.items():
        set_committed_value(instance, name, value)
    # Needs the primary key, and forgets the changes that were not flushed: one of a collection would be added to it.
    make_transient_to_detached(instance)
    for name, value in related.items():
        set_committed_value(instance, name, value)


__all__ = ["put_back"]
