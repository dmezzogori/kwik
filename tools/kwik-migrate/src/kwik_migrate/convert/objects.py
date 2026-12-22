"""
The attributes of objects that a function reads where an async session cannot load them.

A function is read from its first statement to its last, with what each name may hold at that point: both branches of an
``if``, a loop until nothing new comes up, an exception from any statement of a ``try``. Two kinds of reads are found:
of a relationship that loads lazily, on an object that was loaded without it, and of an attribute whose value a flush or
an expiration has removed. What an object lacks is one missing load, so it is found once on each path.

Only names are followed, and the collections, rows and relationships that lead to an object from one. An object that is
kept in an attribute or a dictionary, or that another function is given or returns, is not: but for the methods of
CRUD classes, whose code is read to see what they load.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Literal

import libcst
from libcst import matchers
from libcst.matchers import findall

from kwik_migrate.convert.loaded import (
    NOTHING,
    UNSEEN,
    Entity,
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
    many,
    started,
)
from kwik_migrate.convert.loading import MAX_DEPTH, WITHOUT_LOADING, CallReader
from kwik_migrate.convert.models import DYNAMIC, RAISE, UNMAPPED, Models
from kwik_migrate.convert.scopes import Assigned, bound_names, parameters_of

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Sequence

    from kwik_migrate.convert.loaded import Cause, Key, Step, Value, Values
    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.session_calls import SessionCalls
    from kwik_migrate.convert.symbols import FunctionInfo

WITH_QUERY = "with a query"
"""How a relationship is loaded that comes with its object, for one that no query gave."""
PROVEN = frozenset({"select", "True", DYNAMIC, RAISE, WITH_QUERY})
"""The values of ``lazy`` with which a relationship is not there; any other is one that cannot be read."""

MAX_ROUNDS = 5
"""How often a loop is read: each time, what its end leaves is there at its start."""

Doubt = Literal["class", "loads"]


@dataclass(frozen=True)
class LazyRead:
    """
    A read of the ``relationship`` of an ``entity`` that does not have it; ``lazy`` says how it is loaded.

    ``doubt`` says what is not proven: the class of the object, or that it lacks the relationship. The assignment of a
    collection is one, because it reads the old one.
    """

    node: libcst.Attribute = field(compare=False)
    entity: Entity
    relationship: str
    lazy: str
    doubt: Doubt | None


@dataclass(frozen=True)
class StaleRead:
    """A read of an attribute that ``cause`` left without a value; the assignment of a collection is one too."""

    node: libcst.Attribute = field(compare=False)
    cause: Cause


class ObjectReader:
    """Reads the functions of a project."""

    def __init__(self, sessions: SessionCalls) -> None:
        """Read the functions of the project of ``sessions``."""
        self.sessions = sessions
        self.symbols = sessions.symbols
        self.models = Models(self.symbols)
        self._gives: dict[tuple[str, int, str | None], Values] = {}
        self._constants: dict[tuple[str, int], Values] = {}

    def read(self, info: FunctionInfo) -> list[LazyRead | StaleRead]:
        """Return the reads of a function that need a query, in the order in which they are found."""
        walker = _Walker(self, info.scope, 0)
        walker.run_function(info.node)
        return list(walker.found.values())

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
                values = walker.returned
            self._gives[key] = values
        return self._gives[key]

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
        self.found: dict[libcst.CSTNode, LazyRead | StaleRead] = {}
        """What is found at each attribute; a loop is read several times, and the last time knows most."""
        self.returned: Values = NOTHING
        self._breaks: list[list[State | None]] = []
        self._continues: list[list[State | None]] = []

    # -- statements --------------------------------------------------------------------------------------------

    def run_function(self, node: libcst.FunctionDef) -> None:
        """Read the body of a function."""
        self._run(node.body)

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
                self.value(test)
                before = self.state.copy()
                self._run(body)
                end, self._state = self._state, before
                if orelse is not None:
                    self._statement(orelse) if isinstance(orelse, libcst.If) else self._run(orelse)
                self._state = join([end, self._state])
            case libcst.For(target=target, iter=source):
                items = iterate(self.value(source))
                self._loop(node, lambda: self._store(target, items), {one.key for one in entities(items)})
            case libcst.While(test=test):
                self._loop(node, lambda: self.value(test))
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
                if value is not None:
                    self.returned |= self.value(value)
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

    def _loop(self, node: libcst.For | libcst.While, start: Callable[[], object], items: Collection[Key] = ()) -> None:
        head, breaks = self.state, []
        for _ in range(MAX_ROUNDS):
            self._state = head.copy()
            start()
            self._breaks.append([])
            self._continues.append([])
            self._run(node.body)
            breaks = self._breaks.pop()
            end = join([self._state, *self._continues.pop()])
            following = join([head, end])
            if end is None or following == head:
                break
            # Where the loop does not run there are no items, so what is noted of them is so on each path.
            noted = frozenset(note for note in end.noted if note[0] in items)
            head = replace(following, noted=following.noted | noted)
        self._state = head.copy()
        if node.orelse is not None:
            self._run(node.orelse)
        self._state = join([self._state, *breaks])

    def _try(self, node: libcst.Try | libcst.TryStar) -> None:
        raised: State | None = self.state.copy()
        for statement in self._statements(node.body):
            if self._state is None:
                break
            self._statement(statement)
            raised = join([raised, self._state])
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
        state.forget({name})
        state.values[name] = values
        state.tracks.pop(name, None)
        if track is not None:
            state.tracks[name] = track

    def _write(self, holder: libcst.Name, attribute: str | None, value: libcst.BaseExpression | None) -> None:
        """Note an assignment to an attribute of the object under a name; None for one whose name is not known."""
        name, state = holder.value, self.state
        track = state.tracks.get(name, Track())
        if attribute is None:
            state.tracks[name] = replace(track, is_changed=True)
            return
        state.tracks[name] = track.write(attribute, is_sql=self._models.is_sql(value, self._scope))
        self._hold(name, attribute)
        if value is not None:
            self._relate([value])

    def _hold(self, name: str, attribute: str) -> None:
        """Note that the objects under a name have a value of an attribute."""
        self.state.change(name, lambda one: replace(one, held=one.held | {attribute}))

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
                return self._call(node)
            case libcst.Await(expression=inner):
                return self.value(inner)
            case libcst.NamedExpr(target=target, value=inner):
                values = self.value(inner)
                self._store(target, values, inner)
                return values
            case libcst.IfExp(test=test, body=body, orelse=orelse):
                self.value(test)
                return self.value(body) | self.value(orelse)
            case libcst.BooleanOperation(left=left, operator=operator, right=right):
                first, second = self.value(left), self.value(right)
                return first | second if isinstance(operator, libcst.Or) else second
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

    def _visit(self, node: libcst.CSTNode) -> None:
        """Read the expressions in a node that gives nothing of interest."""
        for child in node.children:
            if isinstance(child, libcst.BaseExpression):
                self.value(child)
            elif not isinstance(child, libcst.BaseParenthesizableWhitespace | libcst.Annotation):
                self._visit(child)

    def _name(self, node: libcst.Name) -> Values:
        values = self.state.values.get(node.value)
        return self._defined(node) if values is None else values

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
        outer = self.state
        self._state = outer.copy()
        loop: libcst.CompFor | None = node.for_in
        while loop is not None:
            self._store(loop.target, iterate(self.value(loop.iter)))
            for condition in loop.ifs:
                self.value(condition.test)
            loop = loop.inner_for_in
        values = [self.value(part) for part in parts]
        self._leave(outer)
        return values[-1]

    def _leave(self, outer: State) -> None:
        """Go back to the state around an expression with names of its own."""
        outer.noted = self.state.noted
        self._state = outer

    def _lambda(self, node: libcst.Lambda, first: Values = NOTHING) -> Values:
        """Read a lambda where it is written, with ``first`` as its first argument, and return what it gives."""
        outer = self.state
        self._state = outer.copy()
        for position, (_, param) in enumerate(parameters_of(node.params)):
            self._bind(param.name.value, NOTHING if position else first)
        values = self.value(node.body)
        self._leave(outer)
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
        self._read(node, objects, method)
        if not objects:
            return self._other_attribute(node, values)
        if method in WITHOUT_LOADING and isinstance(node.value, libcst.Name) and objects[0].stage == "new":
            self._hold(node.value.value, attribute)
        found: set[Value] = set()
        for one in objects:
            target = None if one.cls is None else self._models.target(one.cls, attribute)
            if target is None:
                continue
            below = one.loads.below(one.cls, attribute, self._reader.is_related)
            if attribute in one.held:
                below |= UNSEEN  # another object may have been assigned
            if (back := self._models.inverse(one.cls or "", attribute)) is not None:
                # The session has the object already, so what leads back to it sends no query.
                step: tuple[Step, ...] = ((target.cls, back),)
                below |= one.loads.after(step) | Loads(frozenset({step, (*step, (one.cls, attribute))}))
            name = f"{(one.cls or '').rpartition('.')[2]}.{attribute}"
            given = Entity(target.cls, one.at, below, one.place, (*one.via, name))
            if target.is_many is not False:
                found.add(Many(frozenset({given})))
            if not target.is_many:
                found.add(given)
        return frozenset(found)

    def _read(self, node: libcst.Attribute, objects: Sequence[Entity], method: str | None = None) -> None:
        """Note the read of an attribute that an object does not have, unless a read before it is noted for the same."""
        attribute, state = node.attr.value, self.state
        name = node.value.value if isinstance(node.value, libcst.Name) else ""
        left = [one for one in objects if (one.key, attribute) not in state.noted]
        if (objects and not left) or (name, attribute) in state.noted:
            return
        found: LazyRead | StaleRead | None
        if (cause := self._stale(node, name, left)) is not None:
            found = StaleRead(node, cause)
        else:
            found = self._lazy(node, left, method)
        if found is not None:
            self.found[node] = found
            state.noted |= {(key, attribute) for key in ({one.key for one in left} or {name})}

    def _stale(self, node: libcst.Attribute, name: str, objects: Sequence[Entity]) -> Cause | None:
        """Return the flush or expiration that removed the value of an attribute."""
        attribute, track = node.attr.value, self.state.tracks.get(name)
        if attribute in UNMAPPED or attribute.startswith("__"):
            return None
        cause = next((one.expired for one in objects if one.expired), None) if track is None else track.cause(attribute)
        if cause is None:
            return None
        classes = {one.cls for one in objects} or self._classes_under(name)
        is_loaded = any(cls is None or self._models.is_loaded(cls, attribute) for cls in classes)
        return cause if is_loaded else None

    def _lazy(self, node: libcst.Attribute, objects: Sequence[Entity], method: str | None) -> LazyRead | None:
        """Return the read of a relationship that some object lacks."""
        attribute, related = node.attr.value, self._reader.is_related
        left = [
            (one, lazy)
            for one in objects
            if one.stage != "new" and not one.has(attribute, related)
            if (lazy := self._how_loaded(one, attribute)) is not None
            if lazy != DYNAMIC or method not in WITHOUT_LOADING
        ]
        if not left:
            return None
        one, lazy = left[0]
        is_doubtful = (
            one.loads.is_open or len(left) < len(objects) or lazy not in PROVEN or self._may_be_none(one, attribute)
        )
        doubt: Doubt | None = "class" if one.cls is None else "loads" if is_doubtful else None
        name = f"{(one.cls or '').rpartition('.')[2]}.{attribute}"
        return LazyRead(node, one, name, lazy, doubt)

    def _may_be_none(self, one: Entity, attribute: str) -> bool:
        """Tell whether a relationship of an object made here may be None for want of a key, which takes no query."""
        target = None if one.cls is None else self._models.target(one.cls, attribute)
        return one.stage == "made" and not (target and target.is_many) and f"{attribute}_id" not in one.held

    def _how_loaded(self, one: Entity, attribute: str) -> str | None:
        """Return how a relationship is loaded when the object may not have it, None for any other attribute."""
        if one.cls is None:
            return self._models.lazy_names.get(attribute)
        lazy = self._models.lazy(one.cls, attribute)
        if lazy is None and one.stage == "made" and self._models.target(one.cls, attribute) is not None:
            return WITH_QUERY
        return lazy


def _captured(pattern: libcst.CSTNode) -> list[libcst.Name]:
    """Return the names that a pattern of ``match`` binds."""
    found = findall(pattern, matchers.MatchAs() | matchers.MatchStar() | matchers.MatchMapping())
    names = (one.rest if isinstance(one, libcst.MatchMapping) else one.name for one in found)
    return [name for name in names if name is not None]
