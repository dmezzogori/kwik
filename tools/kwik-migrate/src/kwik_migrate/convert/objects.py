"""
The attributes of objects that a function reads where an async session cannot load them.

A function is read from its first statement to its last, with what each name may hold at that point: both branches of an
``if``, a loop until nothing new comes up, an exception from any statement of a ``try``. Two kinds of reads are found:
of a relationship that loads lazily, on an object that was loaded without it, and of an attribute whose value a flush or
an expiration has removed. What an object lacks is one missing load, so it is found once on each path.

Only names are followed, and the collections, rows and relationships that lead to an object from one, the methods of
CRUD classes, whose code is read to see what they load, and any function that makes an object, or gets one that is new,
and gives it back. Of an object that comes from anywhere else, as a parameter, an attribute or the result of another
function, only the class is known, when its type says it: what counts then are the relationships of kwik that raise
unless they are loaded. So a new object that a dictionary or an attribute holds, as after ``self.shelf = Shelf()``, is
not found, though it has no relationships until they are loaded.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from functools import partial, reduce
from itertools import accumulate
from typing import TYPE_CHECKING, Literal

import libcst
from libcst import matchers
from libcst.matchers import findall

from kwik_migrate.convert.inference import argument
from kwik_migrate.convert.loaded import (
    ITEMS,
    MADE_HERE,
    NOTHING,
    UNSEEN,
    Entity,
    GivenBack,
    Loads,
    Many,
    Option,
    State,
    Track,
    change,
    entities,
    fixed,
    item_at,
    iterate,
    join,
    keys_in,
    load,
    many,
    objects_in,
    started,
    united,
)
from kwik_migrate.convert.loading import KEY, MAX_DEPTH, WITHOUT_LOADING, CallReader, NewObject, dotted
from kwik_migrate.convert.models import DEFERRED, DYNAMIC, RAISE, UNMAPPED, models_of
from kwik_migrate.convert.names import CONTEXT
from kwik_migrate.convert.scopes import Assigned, Derived, Received, bound_names, parameters_of

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping, Sequence

    from kwik_migrate.convert.held_reads import Held, HeldReads
    from kwik_migrate.convert.loaded import Cause, Key, Note, Value, Values
    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.session_calls import SessionCalls
    from kwik_migrate.convert.symbols import FunctionInfo

WITH_QUERY = "with a query"
"""How a relationship is loaded that comes with its object, for one that no query gave."""
PROVEN = frozenset({"select", "True", DYNAMIC, RAISE, DEFERRED, WITH_QUERY})
"""The values of ``lazy`` with which a relationship is not there; any other is one that cannot be read."""

MAX_STEPS = 4
"""How many relationships are followed from one to the other."""
MAX_ROUNDS = 5
"""How often a loop is read: each time, what its end leaves is there at its start."""
PART = matchers.Slice() | matchers.CompIf()
"""What leaves items of a list out."""
EMPTY = matchers.List(elements=[]) | matchers.Call(func=matchers.Name("list") | matchers.Name("set"), args=[])
"""What a list begins with that is filled later, with some items or with all of them."""
EXPIRES = matchers.Call(func=matchers.Attribute(attr=matchers.Name("expire") | matchers.Name("expire_all")))

ALL = "*"
"""What stands for all attributes of an object in what is reported already."""

Doubt = Literal["class", "loads"]


@dataclass(frozen=True)
class LazyRead:
    """
    A read of a ``relationship`` that an object does not have; ``lazy`` says how it is loaded.

    ``missing`` is what the attribute would give, for each object that may be read: a property of kwik ``is_far`` from
    the relationship. ``doubt`` says what is not proven: the class of the object, or that it lacks the relationship. The
    assignment of a collection is a read, of the old one.
    """

    node: libcst.Attribute = field(compare=False)
    relationship: str
    lazy: str
    doubt: Doubt | None
    missing: tuple[Entity, ...]
    is_far: bool


@dataclass(frozen=True)
class StaleRead:
    """
    A read of an attribute that ``cause`` left without a value; the assignment of a collection is one too.

    A test ``may_have`` loaded it again since, with an object of that class.
    """

    node: libcst.Attribute = field(compare=False)
    cause: Cause
    may_have: bool = False


@dataclass(frozen=True)
class NameRead:
    """A call of ``hasattr`` or ``getattr`` with a name that is not written out: one of ``relationships`` raises."""

    node: libcst.Call = field(compare=False)
    relationships: tuple[str, ...]
    is_given: bool


@dataclass(frozen=True)
class Expiration:
    """A call of ``expire`` for ``relationships`` that nothing after it in the function loads again, or reads."""

    node: libcst.Call = field(compare=False)
    relationships: tuple[str, ...]


@dataclass(frozen=True)
class StaleObject:
    """A call that reads the attributes of an object, its argument ``given``, after ``cause`` removed all of them."""

    node: libcst.Call = field(compare=False)
    given: libcst.BaseExpression = field(compare=False)
    cause: Cause
    may_have: bool = False


@dataclass(frozen=True)
class RowsKept:
    """A call that raises: it reads the rows of a statement at once, which the server keeps because of ``option``."""

    node: libcst.Call = field(compare=False)
    option: str


Found = LazyRead | StaleRead | StaleObject | NameRead | Expiration | RowsKept


class ObjectReader:
    """Reads the functions of a project."""

    def __init__(self, sessions: SessionCalls, held: HeldReads | None = None) -> None:
        """Read the functions of the project of ``sessions``; ``held`` knows what the fixtures of its tests give."""
        self.sessions = sessions
        self.held = held
        self.symbols = sessions.symbols
        self.models = models_of(self.symbols)
        self._gives: dict[tuple[str, int, str | None], Values] = {}
        self._loads: dict[tuple[str, int], set[str]] = {}
        self._gives_back: dict[tuple[object, ...], GivenBack] = {}
        self._constants: dict[tuple[str, int], Values] = {}
        self.given_new: dict[NewObject, Entity] = {}
        """The objects that functions get just after they are made."""
        self.maker: tuple[str, str] | None = None
        """What made such an object that the function which is read gets, and the name that it has there."""

    def read(self, info: FunctionInfo, given: Mapping[str, Entity] | None = None) -> list[Found]:
        """
        Return the reads of a function that need a query, in the order in which they are found.

        ``given`` has objects that it gets, by their parameter, where more is known of them than their class.
        """
        walker = _Walker(self, info.scope, 0)
        walker.run_function(info.node, given or {})
        return [*walker.found.values(), *walker.left_expired()]

    def note_new(self, given: NewObject, one: Entity) -> None:
        """Note what a function gets just after it is made; of several objects, what one lacks counts."""
        known = self.given_new.setdefault(given, one)
        self.given_new[given] = replace(known, held=known.held & one.held, loads=known.loads & one.loads)

    def read_new(self) -> Iterator[tuple[FunctionInfo, NewObject, LazyRead]]:
        """
        Yield what functions read of objects that are just made, each with the object.

        It is asked once all functions are read; one that gives such an object on adds to them.
        """
        done: dict[NewObject, Entity] = {}
        while left := {given: one for given, one in self.given_new.items() if done.get(given) != one}:
            done |= left
            for given, one in left.items():
                info, self.maker = self.symbols.functions[given.function], (given.maker, given.name)
                for read in self.read(info, {given.parameter: one}):
                    if isinstance(read, LazyRead) and read.doubt is None:
                        yield info, given, read
        self.maker = None

    def is_related(self, one: str, other: str) -> bool:
        """Tell whether an object may be of both classes."""
        return self.symbols.is_subclass(one, other) or self.symbols.is_subclass(other, one)

    def given_by(self, function: str, depth: int, receiver: str | None = None) -> Values:
        """Return what a function of the project returns, as a method when ``receiver`` is the class it is called on."""
        key = (function, depth, receiver)
        if key not in self._gives:
            info = self.symbols.functions[function]
            values = NOTHING
            if depth < MAX_DEPTH:
                walker = _Walker(self, info.scope, depth + 1, receiver)
                walker.run_function(info.node)
                values = walker.returned | (walker.yielded if info.pytest_role == "fixture" else NOTHING)
                self._loads.setdefault((function, depth), set()).update(cls for cls, _ in walker.loads)
            self._gives[key] = values
        return self._gives[key]

    def given_back(self, function: str, depth: int, given: Mapping[str, Entity], receiver: str | None) -> GivenBack:
        """Return the objects that a function returns when it gets new ones, by their parameter; see ``given_by``."""
        # Where the caller made them does not matter here.
        given = {parameter: replace(one, at=(0, 0)) for parameter, one in given.items()}
        key = (function, depth, receiver, frozenset(given.items()))
        if key not in self._gives_back:
            info = self.symbols.functions[function]
            walker = _Walker(self, info.scope, depth + 1, receiver)
            if depth < MAX_DEPTH:
                walker.run_function(info.node, given)
            values = frozenset(value for value in walker.returned if objects_in(frozenset({value})))
            self._gives_back[key] = GivenBack(values, walker.own, walker.left_added, walker.left, walker.left_saved)
        return self._gives_back[key]

    def loaded_by(self, function: str, depth: int) -> set[str]:
        """Return the classes of the objects that a function loads, as far as ``given_by`` has read it."""
        return self._loads.get((function, depth), set())

    def constant(self, name: str, depth: int) -> Values:
        """Return what a variable of a module or class holds, when it is assigned once."""
        key = (name, depth)
        if key not in self._constants:
            values = NOTHING
            match self.symbols.variable_bindings(name):
                case [Assigned(value=value, scope=scope)] if value is not None and depth < MAX_DEPTH:
                    values = self.evaluate(value, scope, depth)
            self._constants[key] = values
        return self._constants[key]

    def evaluate(self, value: libcst.BaseExpression, scope: Scope, depth: int) -> Values:
        """Return what an expression outside of any function gives."""
        return _Walker(self, scope, depth + 1).value(value)


class _Walker(CallReader):
    """Reads one function."""

    def __init__(self, reader: ObjectReader, scope: Scope, depth: int, receiver: str | None = None) -> None:
        super().__init__(reader, scope, depth, receiver)
        self.found: dict[libcst.CSTNode, Found] = {}
        """What is found at each attribute; a loop is read several times, and the last time knows most."""
        self.returned: Values = NOTHING
        self.left_added: set[Key] = set()
        """What is added to the session, and not flushed, where the function ends."""
        self.left_saved: set[Key] = set()
        """What is committed there."""
        self.left: dict[str, set[Entity | None]] = {}
        """What the objects that it got as new ones are there, by their parameter: None for one without a name."""
        self._expires = False
        """Whether it is a test that expires objects: what its fixtures give matters then."""
        self.yielded: Values = NOTHING
        self._breaks: list[list[State | None]] = []
        self._continues: list[list[State | None]] = []

    @property
    def _is_in_loop(self) -> bool:
        return bool(self._breaks)

    def left_expired(self) -> list[Expiration]:
        """Return the calls that expire relationships by their names, which are left like that for other code."""
        told = {one.cause.call for one in self.found.values() if isinstance(one, StaleRead | StaleObject)}
        read = {one.relationship for one in self.found.values() if isinstance(one, LazyRead)}  # under another name
        found: dict[libcst.Call, list[str]] = {}
        for (_, name), (call, cls) in self._expired.items():
            relationship = f"{_last(cls)}.{name}"
            if call not in told and relationship not in read:
                found.setdefault(call, []).append(relationship)
        return [Expiration(call, tuple(related)) for call, related in found.items()]

    # -- statements --------------------------------------------------------------------------------------------

    def run_function(self, node: libcst.FunctionDef, given: Mapping[str, Entity] | None = None) -> None:
        """Read the body of a function; a parameter is what is ``given``, or has the class that its annotation names."""
        self._expires = self._is_test and bool(findall(node.body, EXPIRES))
        self._notes_given = not (given and self._depth)
        outer = self._symbols.raw_functions[self._scope].outer
        for _, param in parameters_of(node.params):
            target = None if param.annotation is None else self._models.named_in(param.annotation.annotation, outer)
            if (new := (given or {}).get(param.name.value)) is not None:
                new = replace(new, at=self._at(param))
                self.own[new.key] = param.name.value
                self._bind(param.name.value, frozenset({new}))
            elif target is not None:
                name, at = param.name.value, self._at(param)
                place = "" if target.is_many else name
                one: Values = frozenset({Entity(target.cls, at, UNSEEN, place, stage="given", on_access=True)})
                self._sources[at, place] = param.name
                self._bind(name, many(one) if target.is_many else one)
        self._run(node.body)
        if self._state is not None:
            self._end()

    def _end(self, values: Values = NOTHING) -> None:
        """Note what the function returns where it ends, and what became of the new objects that it got."""
        state = self.state

        def with_noted(one: Entity) -> Entity:
            """Return an object that is made here with what the function lacks itself: its entry asks to load that."""
            if self.own.get(one.key) != "":
                return one
            return replace(one, held=one.held.union(name for keys, name in state.noted if one.key in keys))

        self.returned |= change(values, with_noted)
        self.left_added |= state.added()
        self.left_saved |= state.saved | state.fresh
        objects = set().union(*map(objects_in, state.values.values()))
        for key, parameter in self.own.items():
            if parameter:
                found = {one for one in objects if one.key == key}
                self.left.setdefault(parameter, set()).update(found or {None})

    def _run(self, body: libcst.BaseSuite | libcst.Else | libcst.Finally) -> None:
        for statement in self._statements(body):
            if self._state is None:
                return
            self._statement(statement)

    @staticmethod
    def _statements(body: libcst.BaseSuite | libcst.Else | libcst.Finally) -> Sequence[libcst.CSTNode]:
        suite = body.body if isinstance(body, libcst.Else | libcst.Finally) else body
        return suite.body

    def _statement(self, node: libcst.CSTNode) -> None:  # noqa: C901, PLR0912
        match node:
            case libcst.SimpleStatementLine(body=parts):
                for part in parts:
                    if self._state is not None:
                        self._simple(part)
            case libcst.If(test=test, body=body, orelse=orelse):
                _, self._state, false = self._test(test)
                self._run(body)
                end, self._state = self._state, false
                if orelse is not None:
                    self._statement(orelse) if isinstance(orelse, libcst.If) else self._run(orelse)
                self._state = join([end, self._state])
            case libcst.For() | libcst.While():
                self._loop(node)
            case libcst.Try() | libcst.TryStar():
                self._try(node)
            case libcst.With(items=items, body=body):
                for item in items:
                    values = self.value(item.item)
                    if item.asname is not None:
                        self._store(item.asname.name, values)
                self._run(body)
            case libcst.Match(subject=subject, cases=cases):
                self.value(subject)
                self._match(cases)
            case libcst.FunctionDef(name=name) | libcst.ClassDef(name=name):
                self._store(name, NOTHING)
            case _:
                self._simple(node)

    def _simple(self, node: libcst.CSTNode) -> None:  # noqa: C901, PLR0912
        match node:
            case libcst.Assign(targets=targets, value=value):
                values = self.value(value)
                for target in targets:
                    self._store(target.target, values, value)
            case libcst.AnnAssign(target=target, value=value, annotation=annotation) if value is not None:
                self._store(target, self._annotated(self.value(value), annotation.annotation), value)
            case libcst.AugAssign(target=target, value=value):
                self.value(target)
                self.value(value)
                self._store(target, NOTHING, value)
            case libcst.Return(value=value):
                self._end(NOTHING if value is None else self.value(value))
                self._state = None
            case libcst.Raise():
                self._visit(node)
                self._state = None
            case libcst.Break() | libcst.Continue():
                (self._breaks if isinstance(node, libcst.Break) else self._continues)[-1].append(self._state)
                self._state = None
            case libcst.Del(target=target):
                for name in bound_names(target):
                    self._store(name, NOTHING)
            case libcst.SimpleStatementSuite(body=parts):
                for part in parts:
                    self._simple(part)
            case libcst.Import() | libcst.ImportFrom() | libcst.Global() | libcst.Nonlocal() | libcst.TypeAlias():
                return
            case _:
                self._visit(node)

    def _loop(self, node: libcst.For | libcst.While) -> None:
        items = iterate(self.value(node.iter)) if isinstance(node, libcst.For) else NOTHING
        name, keys = f"{ITEMS}{self._at(node)}", keys_in(items)
        # The items are there before the loop runs: what expires all objects expires them as well.
        self.state.values[name] = items
        head, breaks = self.state, []
        for _ in range(MAX_ROUNDS):
            self._state = head.copy()
            self._start(node, name)
            self._breaks.append([])
            self._continues.append([])
            self._run(node.body)
            breaks += self._breaks.pop()
            end = join([self._state, *self._continues.pop()])
            following = join([head, end])
            if end is None or following == head:
                break
            # Where the loop does not run there are no items, so what is noted of them is so on each path.
            noted = frozenset(note for note in end.noted if note[0] <= keys)
            head = replace(following, noted=following.noted | noted)
        self._state = head.copy()
        self._state = self._start(node, name)
        if node.orelse is not None:
            self._run(node.orelse)
        self._state = join([self._state, *breaks])
        if self._state is None or end is None or breaks or not items:
            return
        # What the loop loaded for each item is there in the list that has them. Another list may have more items.
        last = [one for bound in bound_names(node.target) for one in end.objects(bound.value)]
        listed = {name.value for name in findall(node.iter, matchers.Name())}
        whole = set() if findall(node.iter, PART) else listed
        is_part = not whole or any(findall(value, PART | EMPTY) for name in listed for value in self._assigned(name))
        for key in {one.key for one in last}:
            names = frozenset.intersection(*(one.held for one in last if one.key == key))
            is_fresh = all(one.expired is None for one in last if one.key == key)
            for other, values in self._state.values.items():
                after = load(values, {key}, names)
                after = change(after, partial(_without_expiration, key)) if is_fresh else after
                self._state.values[other] = united(values | after) if is_part and other not in whole else after

    def _assigned(self, name: str) -> list[libcst.BaseExpression]:
        """Return the values that a variable is assigned, or the ones that they are a part of."""
        values = []
        for binding in self._scope.bindings.get(name, ()):
            match binding:
                case Assigned(value=value) | Derived(source=value) if value is not None:
                    values.append(value)
        return values

    def _start(self, node: libcst.For | libcst.While, items: str) -> State | None:
        """Begin a round of a loop over what the name ``items`` holds, and return what holds where it ends instead."""
        if isinstance(node, libcst.While):
            _, self._state, left = self._test(node.test)
            return left
        left = self.state.copy()
        self._store(node.target, self.state.values[items])
        self._name_items(node)
        return left

    def _name_items(self, loop: libcst.For | libcst.CompFor) -> None:
        """Note what a loop goes over, which may be names that its variable has."""
        if isinstance(loop.target, libcst.Name):
            self._named[loop.target.value] = loop.iter

    def _try(self, node: libcst.Try | libcst.TryStar) -> None:
        raised: State | None = self.state.copy()
        begun, self._begun = self._begun, []
        for statement in self._statements(node.body):
            if self._state is None:
                break
            self._statement(statement)
            raised = join([raised, *self._begun, self._state])
        self._begun = begun
        if self._state is not None and node.orelse is not None:
            self._run(node.orelse)
        ends = [self._state]
        for handler in node.handlers:
            self._state = raised.copy()
            if handler.name is not None:
                self._store(handler.name.name, NOTHING)
            self._run(handler.body)
            ends.append(self._state)
        after = join(ends)
        if node.finalbody is not None:
            self._state = join([after, raised])
            self._run(node.finalbody)
            after = None if after is None else self._state
        self._state = after

    def _match(self, cases: Sequence[libcst.MatchCase]) -> None:
        before = self.state
        ends: list[State | None] = [before]
        for case in cases:
            self._state = before.copy()
            for name in _captured(case.pattern):
                self._store(name, NOTHING)
            if case.guard is not None:
                self.value(case.guard)
            self._run(case.body)
            ends.append(self._state)
        self._state = join(ends)

    # -- assignments -------------------------------------------------------------------------------------------

    def _store(
        self, target: libcst.BaseExpression, values: Values, source: libcst.BaseExpression | None = None
    ) -> None:
        """Assign ``values``, which ``source`` gives, to a target."""
        match target:
            case libcst.Name(value=name):
                self._bind(name, values, source)
            case libcst.Tuple(elements=elements) | libcst.List(elements=elements):
                has_star = any(isinstance(element, libcst.StarredElement) for element in elements)
                for position, element in enumerate(elements):
                    self._store(element.value, NOTHING if has_star else item_at(values, position))
            case libcst.Attribute(value=holder, attr=libcst.Name(value=attribute)):
                replaced = [one for one in entities(self.value(holder)) if self._is_collection(one, attribute, source)]
                if replaced:
                    self._read(target, replaced)
                if name := dotted(target):
                    self.state.unbind(name)
                if isinstance(holder, libcst.Name):
                    self._write(holder, attribute, source)
            case _:
                self._visit(target)

    def _is_collection(self, one: Entity, attribute: str, value: libcst.BaseExpression | None) -> bool:
        """Tell whether an attribute is a relationship to many objects, by its definition or by what it is assigned."""
        target = None if one.cls is None else self._models.target(one.cls, attribute)
        if target is not None and target.is_many is not None:
            return target.is_many
        is_related = target is not None or self._how_loaded(one, attribute) is not None
        return is_related and isinstance(value, libcst.List | libcst.ListComp | libcst.Set | libcst.SetComp)

    def _bind(self, name: str, values: Values, source: libcst.BaseExpression | None = None) -> None:
        state = self.state
        track = state.tracks.get(source.value) if isinstance(source, libcst.Name) else None
        track = started(values) if track is None else track
        self._named.pop(name, None)
        state.unbind(name)
        state.values[name] = values
        if track is not None:
            state.tracks[name] = track

    def _write(self, holder: libcst.Name, attribute: str | None, value: libcst.BaseExpression | None) -> None:
        """Note an assignment to an attribute of the object under a name; None for one whose name is not known."""
        name, state = holder.value, self.state
        track = state.tracks.get(name, Track())
        if attribute is None:
            state.tracks[name] = replace(track, is_changed=True)
            return
        self._expired.pop((name, attribute), None)
        state.tracks[name] = track.write(attribute, is_sql=self._models.is_sql(value, self._scope))
        self._hold(name, attribute)
        if value is not None:
            self._relate([value])

    def _hold(self, name: str, attribute: str) -> None:
        """Note that the objects under a name have a value of an attribute."""
        self.state.change(name, lambda one: replace(one, held=one.held | {attribute}), MADE_HERE)

    def _annotated(self, values: Values, annotation: libcst.BaseExpression) -> Values:
        """Return values with the class that an annotation gives to the objects whose class is not known."""
        target = self._models.named_in(annotation, self._scope)
        return values if target is None else change(values, lambda one: replace(one, cls=one.cls or target.cls))

    # -- expressions -------------------------------------------------------------------------------------------

    def value(self, node: libcst.BaseExpression) -> Values:  # noqa: C901, PLR0911, PLR0912
        """Read an expression, and return what it may give."""
        match node:
            case libcst.Name():
                return self._name(node)
            case libcst.Attribute():
                return self._attribute(node)
            case libcst.Call():
                return self._call(node) or self._given(node)
            case libcst.Await(expression=inner):
                return self.value(inner) or self._given(node)
            case libcst.Yield(value=libcst.BaseExpression() as inner):
                self.yielded |= self.value(inner)
                return NOTHING
            case libcst.NamedExpr(target=target, value=inner):
                values = self.value(inner)
                self._store(target, values, inner)
                return values
            case libcst.IfExp(test=test, body=body, orelse=orelse):
                _, self._state, false = self._test(test)
                values, end = self.value(body), self._state
                self._state = false
                values |= self.value(orelse)
                self._state = join([end, self._state])
                return united(values)
            case libcst.BooleanOperation():
                values, *states = self._test(node)
                self._state = join(states)
                return values
            case libcst.Tuple(elements=elements) | libcst.List(elements=elements) | libcst.Set(elements=elements):
                return self._collection(node, elements)
            case libcst.ListComp(elt=elt) | libcst.SetComp(elt=elt) | libcst.GeneratorExp(elt=elt):
                return many(self._comprehension(node, [elt]))
            case libcst.DictComp(key=key, value=value):
                self._comprehension(node, [key, value])
                return NOTHING
            case libcst.Subscript():
                return self._subscript(node)
            case libcst.Lambda():
                self._lambda(node)
                return NOTHING
            case _:
                self._visit(node)
                return NOTHING

    def _test(self, node: libcst.BaseExpression) -> tuple[Values, State | None, State | None]:
        """Read a condition, and return what it may give, and what holds where it is true and where it is false."""
        match node:
            case libcst.BooleanOperation(left=left, operator=operator, right=right):
                is_and = isinstance(operator, libcst.And)
                first, true, false = self._test(left)
                self._state = true if is_and else false
                second, yes, no = self._test(right)
                return (second, yes, join([false, no])) if is_and else (united(first | second), join([true, yes]), no)
            case libcst.UnaryOperation(operator=libcst.Not(), expression=inner):
                _, true, false = self._test(inner)
                return NOTHING, false, true
        values = self.value(node)
        return values, self.state, self.state.copy()

    def _visit(self, node: libcst.CSTNode) -> None:
        """Read the expressions in a node that gives nothing of interest."""
        for child in node.children:
            if isinstance(child, libcst.BaseExpression):
                self.value(child)
            elif not isinstance(child, libcst.BaseParenthesizableWhitespace | libcst.Annotation):
                self._visit(child)

    def _name(self, node: libcst.Name) -> Values:
        found = self.state.values.get(node.value) or self._made_in_fixture(node)
        return found or self._given(node) or self._defined(node)

    def _made_in_fixture(self, node: libcst.Name) -> Values:
        """Return what a fixture that a test requests has made with a factory of kwik."""
        name, symbols = node.value, self._symbols
        if self._scope.module not in symbols.test_modules:
            return NOTHING
        match symbols.possible_bindings(name, self._scope):
            case _, [Received(function=function, position=position)] if name in symbols.fixture_parameters(function):
                fixtures = [one and one.function for one in symbols.fixtures_filling(function, name)]
                given = [self._given_by_fixture(one.name) if one else NOTHING for one in fixtures]
                made = entities(NOTHING.union(*given))
                # No statement gives what a factory makes, so that has no place for options.
                if made and all(given) and all(one.cls in self._factory_models and one.place is None for one in made):
                    at = self._at(function.parameters[position][1])
                    self._sources[at, ""] = node
                    self.state.values[name] = frozenset(replace(one, at=at) for one in made)
        return self.state.values.get(name, NOTHING)

    def _given_by_fixture(self, name: str) -> Values:
        """Return what a fixture gives; what it has expired comes with the function that has the call."""

        def of_fixture(one: Entity) -> Entity:
            if one.expired is None:
                return one
            cause = replace(one.expired, function=one.expired.function or name)
            self._loaded.setdefault(cause, {*self.loads})  # what the test has loaded before it reads the object
            return replace(one, expired=cause)

        return change(self._reader.given_by(name, self._depth), of_fixture)

    def _given(self, node: libcst.BaseExpression) -> Values:
        """Return the object that a function gets from elsewhere, of which its type says the class and nothing else."""
        cls, name, state = self._type(node), dotted(node), self.state
        is_typed = cls is not None and self._models.is_mapped(cls)
        held = (
            self._reader.held.held(node, self._scope) if self._expires and not is_typed and self._reader.held else None
        )
        if not is_typed and held is None:
            return NOTHING
        root = name.partition(".")[0]
        is_own = not name or state.has(root) or self._symbols.resolve(libcst.Name(root), self._scope) is not None
        # Nothing is loaded with the user of a context, but the function may have made the context itself.
        holder = self._type(node.value) if isinstance(node, libcst.Attribute) and not is_own else None
        loads = Loads(is_open=not self._symbols.is_subclass(holder or "", CONTEXT))
        at, expired = (0, 0) if name else self._at(node), None if is_own else state.expired
        self._sources[at, name] = node
        one = Entity(cls, at, loads, name, expired=expired, stage="given", on_access=True)
        found = frozenset({one}) if held is None else _objects_of(held, one)
        if name and found:
            state.values[name] = found
        return found

    def _collection(self, node: libcst.BaseExpression, elements: Sequence[libcst.BaseElement]) -> Values:
        items = [self.value(element.value) for element in elements]
        is_starred = [isinstance(element, libcst.StarredElement) for element in elements]
        if not any(is_starred) and not isinstance(node, libcst.Set):
            return fixed(tuple(items))
        inside = (iterate(item) if has_star else item for item, has_star in zip(items, is_starred, strict=True))
        # What is not known may be a loader option.
        return many(NOTHING.union(*(values or {Option(UNSEEN)} for values in inside)))

    def _comprehension(self, node: libcst.BaseComp, parts: Sequence[libcst.BaseExpression]) -> Values:
        """Read a comprehension, whose names are its own, and return what the last of ``parts`` gives."""
        loop: libcst.CompFor | None = node.for_in
        items, found, noted = iterate(self.value(node.for_in.iter)), NOTHING, None
        outer, named = self.state, {**self._named}
        self._state = outer.copy()
        while loop is not None:
            found |= items
            self._store(loop.target, items)
            self._name_items(loop)
            for condition in loop.ifs:
                _, self._state, false = self._test(condition.test)
                # Each item comes to the first condition, and not to what follows it.
                noted = self.state.noted & false.noted if noted is None else noted
            loop = loop.inner_for_in
            items = NOTHING if loop is None else iterate(self.value(loop.iter))
        values = [self.value(part) for part in parts]
        self._leave(outer, found, self.state.noted if noted is None else noted)
        self._named = named
        return values[-1]

    def _leave(self, outer: State, items: Values, noted: frozenset[Note]) -> None:
        """Go back to the state around an expression that has names of its own, and runs where there are ``items``."""
        keys = keys_in(items)
        outer.noted |= {note for note in noted if note[0] <= keys}
        self._state = outer

    def _lambda(self, node: libcst.Lambda, first: Values = NOTHING) -> Values:
        """Read a lambda where it is written, with ``first`` as its first argument, and return what it gives."""
        outer = self.state
        self._state = outer.copy()
        for position, (_, param) in enumerate(parameters_of(node.params)):
            self._bind(param.name.value, NOTHING if position else first)
        values = self.value(node.body)
        self._leave(outer, first, self.state.noted)
        return values

    def _subscript(self, node: libcst.Subscript) -> Values:
        values = self.value(node.value)
        for element in node.slice:
            self._visit(element)
        match node.slice:
            case [libcst.SubscriptElement(slice=libcst.Slice())]:
                return many(iterate(values))
            case [libcst.SubscriptElement(slice=libcst.Index(value=libcst.Integer(value=text)))]:
                return item_at(values, int(text, 0))
        return frozenset().union(*(value.items for value in values if isinstance(value, Many)))

    # -- attributes --------------------------------------------------------------------------------------------

    def _attribute(self, node: libcst.Attribute, method: str | None = None) -> Values:
        """Read an attribute; ``method`` is what is called on it."""
        values, attribute = self.value(node.value), node.attr.value
        objects = entities(values)
        if self._expires and attribute == KEY:
            self._note_key(node, objects)
        self._read(node, objects, method)
        if (known := self.state.values.get(dotted(node))) is not None:
            return known
        if not objects:
            return self._given(node) or self._other_attribute(node, values)
        if method in WITHOUT_LOADING and isinstance(node.value, libcst.Name) and objects[0].stage == "new":
            self._hold(node.value.value, attribute)
        found: set[Value] = set()
        for one in objects:
            if one.back is not None and one.back[0] == attribute:
                found.add(one.back[1])
                continue
            *way, last = self._models.reads(one.cls, attribute)
            holder = reduce(self._related, way, one)
            target = None if holder.cls is None else self._models.target(holder.cls, last)
            if target is None or len(one.via) >= MAX_STEPS:
                continue
            given = self._related(holder, last)
            if target.is_many is not False:
                found.add(Many(frozenset({given})))
            if not target.is_many:
                found.add(given)
        return frozenset(found) or self._given(node)

    def _related(self, one: Entity, attribute: str) -> Entity:
        """Return the object that a relationship of another one gives."""
        target = None if one.cls is None else self._models.target(one.cls, attribute)
        cls, is_related = None if target is None else target.cls, self._reader.is_related
        below = one.loads.below(one.cls, attribute, is_related)
        if attribute in one.held:
            below |= UNSEEN  # another object may have been assigned
        held = frozenset(name.removeprefix(f"{attribute}.") for name in one.held if name.startswith(f"{attribute}."))
        is_under = one.under == len(one.via) and one.loads.cover(one.cls, attribute, is_related)
        via = (*one.via, f"{_last(one.cls)}.{attribute}")
        inverse = self._models.inverse(one.cls or "", attribute)
        back = None if inverse is None else (inverse, one)
        under, stage = one.under + is_under, "given" if one.stage == "given" else "loaded"
        return Entity(cls, one.at, below, one.place, via, under, back, held, stage=stage, on_access=one.on_access)

    def _read(self, node: libcst.Attribute, objects: Sequence[Entity], method: str | None = None) -> None:
        """Note the read of an attribute that an object does not have, unless a read before it is noted for the same."""
        attribute, state, name = node.attr.value, self.state, dotted(node.value)
        keys = frozenset(one.key for one in objects) or frozenset({name})
        left = [one for one in objects if (frozenset({one.key}), attribute) not in state.noted]
        if (objects and not left) or (keys, attribute) in state.noted:
            return
        if (keys, ALL) in state.noted and not self._is_left_out(name, left, attribute):
            return
        found: LazyRead | StaleRead | None
        if (cause := self._stale(node, name, left)) is not None:
            classes = {one.cls for one in left} or self._classes_under(name)
            found = StaleRead(node, cause, any(self._may_have_loaded(cause, cls, attribute, left) for cls in classes))
        else:
            found = self._lazy(node, left, method)
        if found is not None:
            self.found[node] = found
            state.noted |= {(keys, attribute)}

    def _is_left_out(self, name: str, objects: Sequence[Entity], attribute: str) -> bool:
        """Tell whether an attribute is lazy or deferred, which a refresh of the whole object leaves out."""
        classes = {one.cls for one in objects} or self._classes_under(name)
        return any(cls is not None and self._models.lazy(cls, attribute) is not None for cls in classes)

    def _read_all(self, node: libcst.Call, given: dict[libcst.CSTNode, Values]) -> None:
        """Note, once for an object, that a call reads all of its attributes when an expiration has removed them."""
        given_, state = argument(node, 0, "obj"), self.state
        objects = [one for one in entities(given.get(given_, NOTHING)) if one.stage != "new"]
        track = state.tracks.get(dotted(given_))
        left = [one.expired for one in objects if one.expired and not one.held] if track is None else [track.expired]
        cause = None if track is not None and track.kept else next(iter(left), None)
        keys = frozenset(one.key for one in objects) or frozenset({dotted(given_)})
        if cause is not None and given_ is not None and (keys, ALL) not in state.noted:
            may_have = any(self._may_have_loaded(cause, one.cls, "", objects) for one in objects)
            self.found[node] = StaleObject(node, given_, cause, may_have)
            state.noted |= {(keys, ALL)}

    def _refuse(self, node: libcst.Call, option: str) -> None:
        self.found[node] = RowsKept(node, option)

    def _read_by_name(self, node: libcst.Call, objects: Sequence[Entity], names: set[str] | None) -> None:
        """
        Note, once for an object, that a name which is not written out may be that of a relationship it lacks.

        ``names`` has those that it may be, None when they are not in sight.
        """
        keys, lacking = frozenset(one.key for one in objects), set[str]()
        possible = self._models.lazy_names if names is None else names & self._models.lazy_names.keys()
        for one in objects:
            for name in possible if one.cls is not None and one.stage != "new" else ():
                lack = self._lacking(one, name)
                if lack is not None and lack[2] != DYNAMIC:
                    lacking.add(f"{_last(one.cls)}.{name}")
        if lacking and (keys, "") not in self.state.noted:
            self.state.noted |= {(keys, "")}
            is_given = all(one.stage == "given" for one in objects)
            self.found[node] = NameRead(node, tuple(sorted(lacking)), is_given=is_given)

    def _stale(self, node: libcst.Attribute, name: str, objects: Sequence[Entity]) -> Cause | None:
        """Return the flush or expiration that removed the value of an attribute."""
        attribute, track = node.attr.value, self.state.tracks.get(name)
        is_property = any(len(self._models.reads(one.cls, attribute)) > 1 for one in objects)
        if is_property or attribute in UNMAPPED or attribute.startswith("__"):
            return None
        left = (one.expired for one in objects if one.expired and attribute not in one.held)
        cause = next(left, None) if track is None else track.cause(attribute)
        if cause is None:
            return None
        classes = {one.cls for one in objects} or self._classes_under(name)
        is_loaded = any(cls is None or self._models.is_loaded(cls, attribute) for cls in classes)
        return cause if is_loaded else None

    def _lazy(self, node: libcst.Attribute, objects: Sequence[Entity], method: str | None) -> LazyRead | None:
        """Return the read of a relationship that some object lacks."""
        attribute, reads = node.attr.value, self._models.reads
        lacking = [(one, self._lacking(one, attribute)) for one in objects if one.stage != "new"]
        left = [(one, lack) for one, lack in lacking if lack and (lack[2] != DYNAMIC or method not in WITHOUT_LOADING)]
        if not left:
            return None
        _, (one, name, lazy) = left[0]
        # Of an object that several statements may give, one is enough; of several objects, each has to lack it.
        certain = {one.key for one, lack in left if not self._is_doubtful(*lack)}
        is_doubtful = len(left) < len(objects) or any(one.key not in certain for one, _ in left)
        doubt: Doubt | None = "class" if one.cls is None else "loads" if is_doubtful else None
        missing = tuple(reduce(self._related, reads(one.cls, attribute), one) for one, _ in left)
        is_far = any(len(reads(one.cls, attribute)) > 1 for one, _ in left)
        return LazyRead(node, f"{_last(one.cls)}.{name}", lazy, doubt, missing, is_far)

    def _lacking(self, one: Entity, attribute: str) -> tuple[Entity, str, str] | None:
        """Return the first relationship that an attribute needs and that is not there: its object, name and kind."""
        reads = self._models.reads(one.cls, attribute)
        for holder, name in zip(accumulate(reads[:-1], self._related, initial=one), reads, strict=True):
            lazy, is_expired = self._how_loaded(holder, name), holder.expired and name not in holder.held
            if lazy is not None and (is_expired or not holder.has(name, self._reader.is_related)):
                return holder, name, lazy
        return None

    def _is_doubtful(self, one: Entity, attribute: str, lazy: str) -> bool:
        """
        Tell whether an object may have a relationship that nothing in sight loads.

        In an object made here, it may be None for want of a key, which takes no query.
        """
        target = None if one.cls is None else self._models.target(one.cls, attribute)
        is_one = target is not None and not target.is_many
        may_be_none = one.stage == "made" and is_one and f"{attribute}_id" not in one.held
        return one.cls is None or one.loads.is_open or lazy not in PROVEN or may_be_none

    def _how_loaded(self, one: Entity, attribute: str) -> str | None:
        """Return how a relationship is loaded when the object may not have it, None for any other attribute."""
        if one.on_access:
            return RAISE if one.cls is not None and self._models.raises(one.cls, attribute) else None
        if one.cls is None:
            return self._models.lazy_names.get(attribute)
        lazy = self._models.lazy(one.cls, attribute)
        if lazy is None and one.stage == "made" and self._models.target(one.cls, attribute) is not None:
            return WITH_QUERY
        return lazy


def _without_expiration(key: Key, one: Entity) -> Entity:
    """Return an object that is loaded again as a whole, when it has a key, and any other as it is."""
    return replace(one, expired=None) if one.key == key else one


def _objects_of(held: Held, one: Entity) -> Values:
    """Return an object that a fixture gives, like ``one``, or a tuple of some: nothing for one without a class."""
    if held.depth is None:
        return NOTHING
    if held.items:
        parts = [(item, replace(one, place=f"{one.place}[{index}]")) for index, item in enumerate(held.items)]
        return fixed(tuple(NOTHING if item is None else _objects_of(item, part) for item, part in parts))
    return frozenset({replace(one, cls=held.model)})


def _last(name: str | None) -> str:
    return (name or "").rpartition(".")[2]


def _captured(pattern: libcst.CSTNode) -> list[libcst.Name]:
    """Return the names that a pattern of ``match`` binds."""
    found = findall(pattern, matchers.MatchAs() | matchers.MatchStar() | matchers.MatchMapping())
    names = (one.rest if isinstance(one, libcst.MatchMapping) else one.name for one in found)
    return [name for name in names if name is not None]
