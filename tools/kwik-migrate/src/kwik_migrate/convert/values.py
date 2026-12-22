"""
What is known of a value by where it comes from: whether it is an async session, a sync one, or may hold one.

A value moves up in one direction only while more of its sources are found, as ``solver`` needs: ``unite`` gives the
least value above two others.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import IntEnum
from functools import cached_property
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable

    import libcst

    from kwik_migrate.convert.scopes import Scope

MAX_DEPTH = 3
"""How many objects inside each other keep what their constructors were given."""


UNTOLD = ""
"""The kind of a value that may be of several."""


class State(IntEnum):
    """
    What a value is.

    ``NONE`` is no value yet, or the literal None. ``PLAIN`` is an object nothing connects to a session that stays sync.
    ``ASYNC`` and ``SYNC`` are sessions, engines, connections and session factories: ``ASYNC`` once the conditions of
    the value hold, ``SYNC`` for certain. ``DOUBT`` is anything a sync one may be part of.
    """

    NONE = 0
    PLAIN = 1
    ASYNC = 2
    SYNC = 3
    DOUBT = 4


class Holds(IntEnum):
    """Whether an object certainly holds a sync session."""

    NONE = 0
    YES = 1
    NO = 2


@dataclass(frozen=True)
class Site:
    """A call of a factory of kwik, in the code of ``scope``."""

    scope: Scope
    call: libcst.Call
    factory: str


@dataclass(frozen=True)
class Passed:
    """Stands for the conditions of a value a call passes, while the function is read: where it is in what is passed."""

    path: tuple[str, ...]


Need = Site | Passed


@dataclass(frozen=True)
class Value:
    """
    What is known of a value.

    ``conditions`` are the calls that must be rewritten for it to be async. ``kind`` is the sync class of SQLAlchemy
    that a session, engine, connection or session factory is of, also when no annotation says so: None for any other
    value, and ``UNTOLD`` when its sources do not agree. ``given`` is what the constructor of an
    object of the class ``cls`` received, by parameter, and None for an object whose construction is not known.
    """

    state: State
    holds: Holds = Holds.NO
    conditions: frozenset[Need] = frozenset()
    cls: str | None = None
    given: tuple[tuple[str, Value], ...] | None = None
    kind: str | None = None

    @property
    def is_sync(self) -> bool:
        """Tell whether the value is certainly sync, or certainly holds something that is."""
        return self.state == State.SYNC or self.holds == Holds.YES

    @cached_property
    def depth(self) -> int:
        """How many objects are inside each other in it."""
        return 0 if self.given is None else 1 + max((value.depth for _, value in self.given), default=0)

    @cached_property
    def _hash(self) -> int:
        return hash((self.state, self.holds, self.conditions, self.cls, self.given, self.kind))

    def __hash__(self) -> int:
        """Return the hash of all fields, computed once: a value is a part of many keys."""
        return self._hash

    def needing(self, conditions: Iterable[Need]) -> Value:
        """Return the value with more conditions."""
        more = self.conditions.union(conditions)
        return self if more == self.conditions else replace(self, conditions=more)

    def of_kind(self, kind: str | None) -> Value:
        """Return the value of a session, engine, connection or session factory with its class."""
        return self if kind is None or kind == self.kind or self.state < State.ASYNC else replace(self, kind=kind)


def has_async(value: Value) -> bool:
    """Tell whether a value is an async session, engine or connection, or an object made with one."""
    return value.state == State.ASYNC or any(has_async(inner) for _, inner in value.given or ())


NONE = Value(State.NONE, Holds.NONE)
LITERAL_NONE = Value(State.NONE)
"""The literal None: it is no session, and an object made with it holds none because of it."""
PLAIN = Value(State.PLAIN)
ASYNC = Value(State.ASYNC)
SYNC = Value(State.SYNC, Holds.YES)
UNPROVEN = Value(State.DOUBT)


def _conditions(values: Iterable[Value]) -> frozenset[Need]:
    return frozenset().union(*(value.conditions for value in values))


def unite(values: Iterable[Value]) -> Value:
    """Return what is known of a value that is one of ``values``."""
    values = set(values)
    known = {value for value in values if value.state != State.NONE}
    if not known:
        return LITERAL_NONE if values and all(value.holds == Holds.NO for value in values) else NONE
    if len(known) == 1:
        return known.pop()
    states = {value.state for value in known}
    state = max(states) if State.SYNC not in states or states == {State.SYNC} else State.DOUBT
    first, *others = known
    given = None
    if first.given is not None and all(value.cls == first.cls and _names(value) == _names(first) for value in others):
        given = tuple((name, unite(dict(value.given or ())[name] for value in known)) for name in _names(first))
    cls = None if given is None else first.cls
    kinds = {value.kind for value in known}
    kind = kinds.pop() if len(kinds) == 1 else UNTOLD
    return Value(state, max(value.holds for value in known), _conditions(known), cls, given, kind)


def rise(values: Iterable[Value]) -> Value:
    """Return the least value above ``values``: the answers to one question while more of its sources are found."""
    values = list(values)
    if all(value.state == State.NONE for value in values):
        return max(values, key=lambda value: value.holds)
    return unite(values)


def _names(value: Value) -> list[str]:
    return [name for name, _ in value.given or ()]


def derive(parts: Iterable[Value]) -> Value:
    """Return what is known of the result of an operation nothing is known of, from its parts."""
    parts = list(parts)
    is_doubtful = any(part.is_sync or part.state == State.DOUBT for part in parts)
    return Value(State.DOUBT if is_doubtful else State.PLAIN, Holds.NO, _conditions(parts))


def hold(parts: Iterable[Value]) -> Value:
    """Return what is known of an object that has all ``parts`` in it."""
    parts = list(parts)
    held = {Holds.YES if part.is_sync else part.holds for part in parts} or {Holds.NO}
    holds = Holds.YES if Holds.YES in held else min(held)
    return Value(derive(parts).state, holds, _conditions(parts))


def build(cls: str, given: Iterable[tuple[str, Value]], others: Iterable[Value] = ()) -> Value:
    """Return a new object of ``cls`` made from the arguments ``given``, by parameter, and ``others``."""
    kept = tuple((name, _shallow(value) if value.depth >= MAX_DEPTH else value) for name, value in given)
    whole = hold([*(value for _, value in kept), *others])
    return Value(whole.state, whole.holds, whole.conditions, cls, kept)


def set_aside(value: Value, path: tuple[str, ...], kept: dict[Need, frozenset[Need]]) -> Value:
    """
    Return ``value`` with its conditions replaced by where it is, and add them to ``kept``.

    A function is then read once for all the calls that pass the same kinds of values, whatever their conditions.
    """
    mark = Passed(path)
    kept[mark] = value.conditions
    given = value.given and tuple((name, set_aside(inner, (*path, name), kept)) for name, inner in value.given)
    return replace(value, conditions=frozenset({mark}), given=given)


def put_back(value: Value, kept: dict[Need, frozenset[Need]]) -> Value:
    """Return ``value`` with the conditions ``set_aside`` has taken out."""
    conditions = frozenset().union(*(kept.get(condition, {condition}) for condition in value.conditions))
    given = value.given and tuple((name, put_back(inner, kept)) for name, inner in value.given)
    return replace(value, conditions=conditions, given=given)


def _shallow(value: Value) -> Value:
    return Value(value.state, value.holds, value.conditions, kind=value.kind)
