"""
What the variables of a function may hold, as far as objects of models go.

A value is a statement, a result, an object of a model or a collection of these. An expression has several when they
depend on the path through the function, and none when nothing is known: what is not known is left out, so the values
are those that an expression *may* have.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from functools import reduce
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Mapping

    import libcst

Step = tuple[str | None, str]
"""An attribute that a loader option names, with its class when it is known."""


@dataclass(frozen=True)
class Cause:
    """
    The call that left attributes without a value, with its code and line: a flush, or an expiration.

    It is one in the function that reads the object. Where that gets the object from a fixture, no call in it shows
    that: ``function`` is then the one that has the call.
    """

    call: libcst.Call = field(repr=False, compare=False)
    code: str
    line: int
    is_flush: bool = False
    function: str = ""


@dataclass(frozen=True)
class Loads:
    """
    The relationships that loader options load, by the path of attributes that leads to each.

    With ``has_all`` they load every relationship. Options that ``is_open`` are not all in sight.
    """

    paths: frozenset[tuple[Step, ...]] = frozenset()
    has_all: bool = False
    is_open: bool = False

    def __or__(self, other: Loads) -> Loads:
        """Return what both load together."""
        return Loads(self.paths | other.paths, self.has_all or other.has_all, self.is_open or other.is_open)

    def __and__(self, other: Loads) -> Loads:
        """Return what each of the two loads."""
        return Loads(self.paths & other.paths, self.has_all and other.has_all, self.is_open and other.is_open)

    def cover(self, cls: str | None, attribute: str, is_related: Callable[[str, str], bool]) -> bool:
        """Tell whether a relationship of ``cls`` is loaded; ``is_related`` tells whether an object may be of both."""
        return self.has_all or any(len(path) == 1 and _fits(path[0], cls, attribute, is_related) for path in self.paths)

    def below(self, cls: str | None, attribute: str, is_related: Callable[[str, str], bool]) -> Loads:
        """Return what is loaded of the objects that a relationship gives."""
        paths = {path[1:] for path in self.paths if len(path) > 1 and _fits(path[0], cls, attribute, is_related)}
        return Loads(frozenset(paths), self.has_all, self.is_open)

    def after(self, prefix: tuple[Step, ...]) -> Loads:
        """Return the same options for the objects at the end of ``prefix``."""
        return replace(self, paths=frozenset((*prefix, *path) for path in self.paths))


def _fits(step: Step, cls: str | None, attribute: str, is_related: Callable[[str, str], bool]) -> bool:
    owner, name = step
    return name == attribute and (owner is None or cls is None or is_related(owner, cls))


UNSEEN = Loads(is_open=True)
"""Options that are not in sight."""


@dataclass(frozen=True)
class Option:
    """A loader option, with the path that the next one in its chain continues."""

    loads: Loads
    path: tuple[Step, ...] = ()


@dataclass(frozen=True)
class Model:
    """A class that is loaded, None when nothing says which; or an alias of it."""

    cls: str | None
    is_alias: bool = False


@dataclass(frozen=True)
class Statement:
    """
    A statement with what each column of its rows is: a ``Model``, or nothing for a value. None when not known.

    ``kept_by`` is the option with which the server keeps the rows until they are read, empty without one.
    """

    items: tuple[Values, ...] | None
    loads: Loads = field(default_factory=Loads)
    kept_by: str = ""


@dataclass(frozen=True)
class Keeping:
    """An engine or connection with such an option, ``kept_by``, for all statements that it runs."""

    kept_by: str


At = tuple[int, int] | tuple[int, int, str]
"""A line and column, with a mark for what the same code has made in a round of a loop before."""
EARLIER, UNDONE = "earlier", "undone"
"""The marks of what is committed, and of what a rollback has undone."""
Key = str | tuple[object, ...]
"""What tells one object from another: where the function gets it and how, or its name when that is not known."""
Note = tuple[frozenset[Key], str]
"""An attribute that is reported as missing: that of an object, or of one of several when it is not known which."""
NAMES: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Entity:
    """
    An object of a model, which a query gave or the function makes.

    ``at`` is the line and column where the function gets it. ``place`` says where its loader options are, empty for
    those of a statement or ``get``, None when there are none, or when they have to name an alias. ``via`` has the
    relationships that lead to it from the object that the query names, as loader options name them, of which options
    load the first ``under``. ``back`` is the one that leads back to an object which the session has, with that object.
    ``held`` has the attributes that got a value since, by an assignment or a ``refresh`` that names them, with those of
    the objects that they lead to as ``shelf.label``. ``expired`` is what removed all values since.

    One that the function makes is ``new`` until a flush has ``made`` its row: it has what it was given then, and none
    of the relationships that a query loads with an object. ``computed`` are the attributes that it was given as SQL.
    One that is ``given`` to the function has its name as ``place``, if it has one, and nothing is known of it but its
    class. What an object lacks may load ``on_access`` when its session is a sync one or not known: only what raises
    counts then.
    """

    cls: str | None
    at: At
    loads: Loads = field(default_factory=Loads)
    place: str | None = ""
    via: tuple[str, ...] = ()
    under: int = 0
    back: tuple[str, Entity] | None = None
    held: frozenset[str] = NAMES
    expired: Cause | None = None
    stage: Literal["new", "made", "loaded", "given"] = "loaded"
    computed: frozenset[str] = NAMES
    on_access: bool = False

    @property
    def key(self) -> Key:
        """What tells the object from others."""
        return (self.at, self.place, self.via)

    def has(self, attribute: str, is_related: Callable[[str, str], bool]) -> bool:
        """Tell whether a relationship is loaded."""
        leads_back = self.back is not None and self.back[0] == attribute
        return leads_back or attribute in self.held or self.loads.cover(self.cls, attribute, is_related)


@dataclass(frozen=True)
class Many:
    """Something that gives ``items`` when it is iterated: a list, or a result of one column."""

    items: Values


@dataclass(frozen=True)
class Fixed:
    """A row or tuple, with what is at each position."""

    items: tuple[Values, ...]


@dataclass(frozen=True)
class Rows:
    """The result of a statement, before a method picks columns or rows; None when the statement is not known."""

    items: tuple[Values, ...] | None
    unknown: Values = frozenset()
    """What the first column gives then."""

    @property
    def first(self) -> Values:
        """What the first column has."""
        if self.items is None:
            return self.unknown
        return self.items[0] if self.items else NOTHING

    @property
    def row(self) -> Values:
        """What a row is."""
        return NOTHING if self.items is None else fixed(self.items)


Value = Model | Statement | Option | Entity | Many | Fixed | Rows | Keeping
Values = frozenset[Value]
NOTHING: Values = frozenset()

ITEMS = "items of "
"""How the name begins under which the items of a loop are kept: that of no variable does."""
MAX_NESTING = 4
"""How many collections inside each other are followed."""
MAX_VALUES = 200
"""How many values one variable may have at one point: with more, nothing is said of it."""


def many(items: Values) -> Values:
    """Return a collection of ``items``: nothing when nothing is known of them."""
    return frozenset({Many(items)}) if items and _depth(items) < MAX_NESTING else NOTHING


def fixed(items: tuple[Values, ...]) -> Values:
    """Return a row or tuple: nothing when nothing is known of what it has, but for an empty one."""
    is_known = not items or any(items)
    return frozenset({Fixed(items)}) if is_known and max(map(_depth, items), default=0) < MAX_NESTING else NOTHING


def _depth(values: Values) -> int:
    """Return how many collections are inside each other in some values."""
    found = 0
    for value in values:
        match value:
            case Fixed(items=parts):
                found = max(found, 1 + max(map(_depth, parts), default=0))
            case Many(items=items):
                found = max(found, 1 + _depth(items))
    return found


def change(values: Values, function: Callable[[Entity], Entity]) -> Values:
    """Return values with each object in them replaced."""

    def one(value: Value) -> Value:
        match value:
            case Entity():
                return function(value)
            case Many(items=items):
                return Many(change(items, function))
            case Fixed(items=items):
                return Fixed(tuple(change(item, function) for item in items))
            case Rows(items=items, unknown=unknown):
                known = None if items is None else tuple(change(item, function) for item in items)
                return Rows(known, change(unknown, function))
        return value

    return frozenset(map(one, values))


NEW = frozenset({"new"})
MADE_HERE = frozenset({"new", "made"})
"""The stages of an object that the function makes: before a flush, and also after it."""


def change_some(
    values: Values, keys: Collection[Key], function: Callable[[Entity], Entity], stages: frozenset[str] = NEW
) -> Values:
    """Return values with the objects replaced that have some ``keys`` and are in one of some ``stages``."""
    return change(values, lambda one: function(one) if one.stage in stages and one.key in keys else one)


def load(values: Values, keys: Collection[Key], names: Iterable[str]) -> Values:
    """Return values in which the objects with some ``keys`` have attributes, also for the objects that lead to them."""

    def loaded(one: Entity) -> Entity:
        held = one.held
        for at, place, via in keys:
            if (at, place, via[: len(one.via)]) == one.key:
                way = "".join(f"{step.rpartition('.')[2]}." for step in via[len(one.via) :])
                held = held.union(f"{way}{name}" for name in names)
        return replace(one, held=held)

    return change(values, loaded)


def entities(values: Values) -> list[Entity]:
    """Return the objects among some values, the one that most is known of first."""
    found = [value for value in values if isinstance(value, Entity)]

    def rank(one: Entity) -> tuple[object, ...]:
        return one.cls is None, one.loads.is_open, one.at, one.cls or "", one.place or "", one.via, sorted(one.held)

    return sorted(found, key=rank)


def objects_in(values: Values) -> set[Entity]:
    """Return the objects in some values, also those in collections."""
    found: set[Entity] = set()
    change(values, lambda one: found.add(one) or one)
    return found


def keys_in(values: Values, stages: frozenset[str] | None = None) -> set[Key]:
    """Return what tells the objects in some values from others, also those in collections: all, or in some stages."""
    return {one.key for one in objects_in(values) if stages is None or one.stage in stages}


def without_entities(values: Values) -> Values:
    """Return the values that have no object in them, as statements and loader options."""
    return frozenset(value for value in values if not keys_in(frozenset({value})))


def merged(values: Values) -> Loads:
    """Return what the loader options in some values load: for several values, what each of them does."""
    found: list[Loads] = []
    for value in values:
        match value:
            case Option(loads=loads):
                found.append(loads)
            case Fixed(items=parts):
                found.append(reduce(Loads.__or__, map(merged, parts), Loads()))
            case Many(items=items):
                found.append(reduce(Loads.__or__, (merged(frozenset({one})) for one in items), Loads()))
            case _:
                found.append(UNSEEN)
    if len(found) == 1:
        return found[0]
    common = frozenset.intersection(*(loads.paths for loads in found)) if found else frozenset()
    return Loads(common, bool(found) and all(loads.has_all for loads in found), is_open=True)


def item_at(values: Values, position: int) -> Values:
    """Return what is at a position of some values."""
    found: set[Value] = set()
    for value in values:
        match value:
            case Fixed(items=items) if -len(items) <= position < len(items):
                found |= items[position]
            case Many(items=inside):
                found |= inside
    return frozenset(found)


def iterate(values: Values) -> Values:
    """Return what iterating some values gives."""
    found: set[Value] = set()
    for value in values:
        match value:
            case Many(items=items):
                found |= items
            case Rows():
                found |= value.row
            case Fixed(items=parts):
                found |= frozenset().union(*parts)
    return frozenset(found)


# -- what became of an object -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Track:
    """
    What a function did to the object under a name.

    ``written`` has the attributes that got a value since the last flush, ``computed`` those that got a SQL expression.
    ``stale`` has the attributes without a value, each with the call that did it. ``expired`` is the call that removed
    every value, but for those ``kept`` since.
    """

    is_added: bool = False
    is_changed: bool = False
    written: frozenset[str] = NAMES
    computed: frozenset[str] = NAMES
    stale: Mapping[str, Cause] = field(default_factory=dict)
    expired: Cause | None = None
    kept: frozenset[str] = NAMES

    def __or__(self, other: Track) -> Track:
        """Return what may be so on either of two paths."""
        expired = [track for track in (self, other) if track.expired is not None]
        return Track(
            self.is_added or other.is_added,
            # A flush loads an expired object again when it was changed, and not when that was on the other path.
            all(track.is_changed for track in expired) if expired else self.is_changed or other.is_changed,
            self.written & other.written,
            self.computed | other.computed,
            {**other.stale, **self.stale},
            self.expired or other.expired,
            frozenset.intersection(*(track.kept for track in expired or (self, other))),
        )

    def cause(self, name: str) -> Cause | None:
        """Return what left an attribute without a value, None when it has one."""
        return self.stale.get(name) or (None if name in self.kept else self.expired)

    def write(self, name: str, *, is_sql: bool) -> Track:
        """Return the track after an assignment to an attribute."""
        track = self.refresh({name})
        computed = track.computed | {name} if is_sql else track.computed
        return replace(track, is_changed=True, written=track.written | {name}, computed=computed)

    def expire(self, names: Iterable[str] | None, cause: Cause) -> Track:
        """Return the track after an expiration of some attributes, or of all, which drops what was assigned to them."""
        if names is None:
            return Track(expired=cause)
        track = self.refresh(names)
        return replace(track, stale={**track.stale, **dict.fromkeys(names, cause)})

    def refresh(self, names: Iterable[str] | None) -> Track:
        """Return the track after some attributes, or all, are loaded again, over what was assigned to them."""
        if names is None:
            return Track()
        return replace(
            self,
            written=self.written.difference(names),
            computed=self.computed.difference(names),
            stale={name: cause for name, cause in self.stale.items() if name not in names},
            kept=self.kept.union(names),
        )

    def flush(self, made: frozenset[str], cause: Cause) -> Track:
        """
        Return the track after a flush that writes the object, when the database has ``made`` the value of attributes.

        To write a changed object that is expired as a whole, SQLAlchemy loads it again.
        """
        is_loaded = self.expired is not None and self.is_changed
        before = Track() if is_loaded else self
        left = (made - self.written) | self.computed
        return Track(stale={**before.stale, **dict.fromkeys(left, cause)}, expired=before.expired, kept=before.kept)


def started(values: Values) -> Track | None:
    """Return the track of a name that gets some values, None when there is no object among them."""
    tracks = [
        Track(written=one.held, computed=one.computed)
        if one.stage == "new"
        else Track(expired=one.expired, kept=one.held if one.expired else NAMES)
        for one in entities(values)
    ]
    return reduce(Track.__or__, tracks) if tracks else None


@dataclass
class State:
    """
    What the names of a function may hold at one point of it, and what became of the objects under them.

    ``noted`` has what is reported already, and ``expired`` is what removed the values of all objects of the session,
    also of those that are read later.

    ``saved`` has the objects made here that a transaction before this one has written, and ``fresh`` those of the last
    one: it ``is_idle`` as long as no other one begins after it, and a rollback does nothing then.
    """

    values: dict[str, Values] = field(default_factory=dict)
    tracks: dict[str, Track] = field(default_factory=dict)
    noted: frozenset[Note] = frozenset()
    expired: Cause | None = None
    saved: frozenset[Key] = frozenset()
    fresh: frozenset[Key] = frozenset()
    is_idle: bool = False

    def copy(self) -> State:
        """Return a state that changes on its own."""
        return replace(self, values=dict(self.values), tracks=dict(self.tracks))

    def has(self, name: str) -> bool:
        """Tell whether a name is known to be bound at this point."""
        return name in self.values or name in self.tracks

    def objects(self, name: str) -> list[Entity]:
        """Return the objects that a name may hold."""
        return entities(self.values.get(name, NOTHING))

    def added(self) -> set[Key]:
        """Return what tells the objects that are added to the session, and written with the next flush."""
        found: set[Key] = set()
        for name in [name for name, track in self.tracks.items() if track.is_added]:
            objects = objects_in(self.values.get(name, NOTHING))
            undone = {one.key for one in objects if one.at[2:] == (UNDONE,)}
            # A name that has another one as well has these on a path where nothing adds them again.
            found |= {one.key for one in objects} - undone or undone
        return found

    def set_apart(self, key: Key, mark: str) -> set[Key]:
        """Tell the objects with a key, under every name, from what the same code makes next; return their new key."""
        found: set[Key] = set()

        def marked(one: Entity) -> Entity:
            if one.key != key:
                return one
            other = replace(one, at=(*one.at[:2], mark))
            found.add(other.key)
            return other

        self.values.update({name: change(values, marked) for name, values in self.values.items()})
        return found

    def begin(self) -> None:
        """Note that a transaction may begin: a call may use the session."""
        if self.is_idle or self.fresh:
            self.saved, self.fresh, self.is_idle = self.saved | self.fresh, frozenset(), False

    def is_new(self, name: str) -> bool:
        """Tell whether a name holds an object that has no row yet, whatever the path."""
        objects = self.objects(name)
        return bool(objects) and all(one.stage == "new" for one in objects)

    def change(self, name: str, function: Callable[[Entity], Entity], stages: frozenset[str] = NEW) -> None:
        """Replace each object under a name; what another name or a list has in ``stages`` may be the same, or not."""
        keys = {one.key for one in self.objects(name) if one.stage in stages}
        for other, values in self.values.items() if keys else ():
            if other != name and not keys.isdisjoint(keys_in(values)):
                self.values[other] = united(values | change_some(values, keys, function, stages))
        if name in self.values:
            self.values[name] = change(self.values[name], function)

    def become(self, one: Entity, other: Entity) -> None:
        """Note, under every name, what became of an object that the function has made and gave to another one."""
        for name, values in self.values.items():
            if one.key not in keys_in(values, MADE_HERE):
                continue
            self.values[name] = change_some(values, {one.key}, lambda _: other, MADE_HERE)
            track = self.tracks.get(name)
            if track is not None and other.stage == "new":
                self.tracks[name] = replace(track, written=track.written | other.held)
            elif track is not None and (one.stage == "new" or other.stage == "loaded"):
                self.tracks[name] = Track()
        if other.stage == "loaded":
            self.forget({one.key})

    def keys(self, name: str) -> set[Key]:
        """Return what tells the objects under a name from others."""
        return {one.key for one in self.objects(name)} or {name}

    def unbind(self, name: str) -> None:
        """Forget what a name or dotted name holds, and what its attributes do."""
        for other in [one for one in {name, *self.values, *self.tracks} if f"{one}.".startswith(f"{name}.")]:
            # An object that is given is told from others by the name, which another one has now.
            keys = {key for of, _ in self.noted for key in of if isinstance(key, tuple) and key[1] == other}
            self.forget({other, *keys})
            self.values.pop(other, None)
            self.tracks.pop(other, None)

    def forget(self, keys: set[Key], names: Iterable[str] | None = None) -> None:
        """Forget that attributes of some objects are reported, all or those with ``names``: they changed since."""
        self.noted = frozenset(
            (of, name) for of, name in self.noted if of.isdisjoint(keys) or (names is not None and name not in names)
        )


@dataclass(frozen=True)
class GivenBack:
    """
    The ``values`` with objects that a function returns, when its caller gives it new ones.

    ``own`` has those that it made, with an empty text, and those that it got, with their parameter; it has ``added``
    some to the session. ``left`` has what may have become of each one that it got, None where that is not known.
    ``saved`` has those that it has committed: a rollback of its caller does not undo them.
    """

    values: Values
    own: Mapping[Key, str]
    added: Collection[Key]
    left: Mapping[str, Collection[Entity | None]]
    saved: Collection[Key]


def join(states: Iterable[State | None]) -> State | None:
    """Return what may be so after any of several paths; None when none of them gets there."""
    joined: State | None = None
    for state in states:
        if state is None:
            continue
        if joined is None:
            joined = state.copy()
            continue
        for name in sorted(joined.tracks.keys() | state.tracks.keys()):
            # Nothing became of an object without a track; a name that is not bound yet has no object.
            both = [one.tracks.get(name, Track()) for one in (joined, state) if one.has(name)]
            joined.tracks[name] = reduce(Track.__or__, both)
        for name in dict.fromkeys((*joined.values, *state.values)):
            both = [one.values.get(name) for one in (joined, state)]
            known = NOTHING.union(*filter(None, both))
            # Where a path has not read an object that the function is given, it is as it was.
            unread = [one.expired for one, values in zip((joined, state), both, strict=True) if values is None]
            fresh = [one for one in entities(known) if unread and one.place == name]
            joined.values[name] = united(known | {replace(one, held=NAMES, expired=unread[0]) for one in fresh})
        joined.noted &= state.noted
        joined.expired = joined.expired or state.expired
        joined.saved |= state.saved
        joined.fresh |= state.fresh
        joined.is_idle &= state.is_idle
    return joined


def united(values: Values) -> Values:
    """
    Return values with at most two of each object, statement and list: with what it has on every path, and on any.

    That tells all there is to know of one attribute, where a value for each path would be too many.
    """
    objects: dict[Entity, list[frozenset[str]]] = {}
    statements: dict[tuple[tuple[Values, ...] | None, str], list[Loads]] = {}
    lists: list[Values] = []
    found: set[Value] = set()
    for value in values:
        match value:
            case Entity(held=held):
                objects.setdefault(replace(value, held=NAMES), []).append(held)
            case Statement(items=items, loads=loads, kept_by=option):
                statements.setdefault((items, option), []).append(loads)
            case Many(items=inside):
                lists.append(inside)
            case _:
                found.add(value)
    for one, names in objects.items():
        found |= {replace(one, held=reduce(both, names)) for both in (frozenset.__and__, frozenset.__or__)}
    for (items, option), options in statements.items():
        found |= {Statement(items, reduce(both, options), option) for both in (Loads.__and__, Loads.__or__)}
    if lists:
        found |= {Many(reduce(frozenset.__and__, lists)), Many(united(reduce(frozenset.__or__, lists)))}
    return frozenset(found) if len(found) <= MAX_VALUES else NOTHING
