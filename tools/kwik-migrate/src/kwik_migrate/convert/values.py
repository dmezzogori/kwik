"""
What is known of a value by where it comes from: whether it is an async session, a sync one, or may hold one.

A value moves up in one direction only while more of its sources are found, as ``solver`` needs: ``unite`` gives the
least value above two others.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import IntEnum
from functools import cached_property
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from collections.abc import Iterable

    import libcst

    from kwik_migrate.convert.scopes import Scope

MAX_DEPTH = 3
"""How many objects inside each other keep what their constructors were given, and containers their items."""
WithKind = Literal["sync", "async", "both", "unknown"]
"""
Which kind of ``with`` enters a context manager, or reads a generator.

Of an ``unknown`` one it is not known whether there is one.
"""
ITSELF: frozenset[tuple[WithKind, ...]] = frozenset({()})
"""What is around a value that no context manager gives."""


UNTOLD = ""
"""The kind of a value that may be of several."""
ANYTHING = "*"
"""The same for an item of a table that code fills with other things too: nothing is said of what is done with it."""
UNSETTLED = frozenset({UNTOLD, ANYTHING})
"""The kinds of a value whose sources do not agree."""
ITEM = "[...]"
"""Stands for any item of a container in the place of a parameter."""
TUPLE = "builtins.tuple"
"""The class of a container whose items are known by their place: ``given`` has them, as ``[0]`` and so on."""
DICT = "builtins.dict"
"""The same for a dictionary that is written out with constant keys, as ``['name']``."""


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


@dataclass(frozen=True)
class Handed:
    """Stands for the callers of ``function``, a qualified name: they give it the value, or what it is made from."""

    function: str


Need = Site | Passed | Handed


@dataclass(frozen=True)
class Value:
    """
    What is known of a value.

    ``conditions`` are the calls that must be rewritten for it to be async, and the functions that are given it.
    ``kind`` is the sync class of SQLAlchemy that a session, engine, connection, transaction or session factory is of,
    also when no annotation says so: None for any other value, and one that is ``UNSETTLED`` when its sources do not
    agree. ``given`` is what the constructor of an object of the class ``cls`` received, by parameter, and None for an
    object whose construction is not known. ``item`` is what is known of any item of a container, and None for any other
    value. ``around`` has the context managers or generators that have to be entered to get it, the outermost first, for
    each of its sources: a sync one for what ``lent()`` gives when ``with lent() as session`` gives this value.
    """

    state: State
    holds: Holds = Holds.NO
    conditions: frozenset[Need] = frozenset()
    cls: str | None = None
    given: tuple[tuple[str, Value], ...] | None = None
    kind: str | None = None
    item: Value | None = None
    around: frozenset[tuple[WithKind, ...]] = ITSELF

    @property
    def is_sync(self) -> bool:
        """Tell whether the value is certainly sync, or certainly holds something that is."""
        return self.state == State.SYNC or self.holds == Holds.YES

    @cached_property
    def depth(self) -> int:
        """How many objects and containers are inside each other in it."""
        inner = [value.depth for _, value in self.given or ()] + ([] if self.item is None else [self.item.depth])
        return 0 if self.given is None and self.item is None else 1 + max(inner, default=0)

    @cached_property
    def _hash(self) -> int:
        parts = (self.state, self.holds, self.conditions, self.cls, self.given, self.kind, self.item, self.around)
        return hash(parts)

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

    def inside(self, manager: WithKind) -> Value:
        """Return what gives this value once one more context manager is entered; only of a session it matters."""
        if self.kind is None:
            return self
        return replace(self, around=frozenset((manager, *managers)[:MAX_DEPTH] for managers in self.around))

    def taken_out(self) -> Value:
        """Return what ``with`` or ``next`` gives for this value: a session that is entered gives itself."""
        return self if self.around == ITSELF else replace(self, around=frozenset(one[1:] for one in self.around))

    @property
    def entered(self) -> frozenset[WithKind | None]:
        """What ``with`` enters for each of its sources, None for the value itself."""
        return frozenset(next(iter(managers), None) for managers in self.around)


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
    is_object = all(value.given is None and value.cls == first.cls for value in known)
    cls = first.cls if is_object or given is not None else None
    kinds = {value.kind for value in known}
    kind = kinds.pop() if len(kinds) == 1 else ANYTHING if ANYTHING in kinds else UNTOLD
    items = {value.item for value in known if value.item is not None}
    if items and any(value.item is None for value in known):
        items.add(PLAIN)  # what another object gives is not known
    item = unite(items) if items else None
    around = frozenset().union(*(value.around for value in known))
    return Value(state, max(value.holds for value in known), _conditions(known), cls, given, kind, item, around)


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


def contain(items: Iterable[Value], others: Iterable[Value] = ()) -> Value:
    """Return a container of ``items``, made from these and ``others``."""
    items = [_shallow(value) if value.depth >= MAX_DEPTH else value for value in items]
    return replace(hold([*items, *others]), item=unite(items))


def pack(items: Iterable[Value]) -> Value:
    """Return a tuple of ``items``, each in its place."""
    return _with_places(TUPLE, enumerate(items))


def pack_by_key(items: Iterable[tuple[str, Value]]) -> Value:
    """Return a dictionary of ``items``, each with its key."""
    return _with_places(DICT, dict(items).items())


def _with_places(cls: str, items: Iterable[tuple[int | str, Value]]) -> Value:
    kept = [(place, _shallow(value) if value.depth >= MAX_DEPTH else value) for place, value in items]
    given = tuple((f"[{place!r}]", value) for place, value in kept)
    return replace(contain(value for _, value in kept), cls=cls, given=given)


def merge(containers: Iterable[Value]) -> Value:
    """Return a container with the items of several ones: by key, when all of them that are not empty have them so."""
    containers = list(containers)
    whole = replace(unite(containers), cls=None, given=None)
    filled = [one for one in containers if one.item != NONE]
    if any(one.cls != DICT for one in filled):
        return whole
    found: dict[str, list[Value]] = {}
    for place, value in (item for one in filled for item in one.given or ()):
        found.setdefault(place, []).append(value)
    return replace(whole, cls=DICT, given=tuple((place, unite(values)) for place, values in found.items()))


def without_keys(value: Value) -> Value:
    """Return a dictionary of which it is not known which item a key has, and any other value as it is."""
    return replace(value, cls=None, given=None) if value.cls == DICT else value


def item_of(value: Value, place: int | str | None = None) -> Value:
    """
    Return what is known of the item of a value at a place, or with a key, or of any item.

    A session is no container: when one is read as such, it is what a generator yields.
    """
    is_placed = value.cls in {TUPLE, DICT} and place is not None
    if is_placed and (found := dict(value.given or ()).get(f"[{place!r}]")) is not None:
        return found
    if value.item is not None:
        return value.item
    return value.taken_out() if value.state >= State.ASYNC and value.kind is not None else derive([value])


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
    item = value.item and set_aside(value.item, (*path, ITEM), kept)
    return replace(value, conditions=frozenset({mark}), given=given, item=item)


def put_back(value: Value, kept: dict[Need, frozenset[Need]]) -> Value:
    """Return ``value`` with the conditions ``set_aside`` has taken out."""
    conditions = frozenset().union(*(kept.get(condition, {condition}) for condition in value.conditions))
    given = value.given and tuple((name, put_back(inner, kept)) for name, inner in value.given)
    return replace(value, conditions=conditions, given=given, item=value.item and put_back(value.item, kept))


def _shallow(value: Value) -> Value:
    return Value(value.state, value.holds, value.conditions, kind=value.kind, around=value.around)
