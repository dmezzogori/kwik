"""
Reads in tests of what a request has unloaded: a relationship or deferred column of an object the session holds.

After each request kwik's client reads the columns of the objects that the session of the test holds again. A
relationship or deferred column that was loaded is unloaded then, unless its mapping loads it with the object, and
reading it would need a query that nothing awaits. An object counts when it was bound before a request, comes from
something that uses the session, and is read after the request in the same function. A call that leads to a request is
one too, and so is one that a fixture of the test sends once the object is there. The object may be an item of a tuple
that is written out where it is unpacked, or that a fixture gives, or in an attribute of an object of the tests, as
``setup`` sets them: then all that other functions give that attribute has to be such an object.

``HeldReads.held`` tells the same of any expression, for the reads that an expiration leaves without a value: a
``CV037`` of ``report_state``. ``HeldReads.made_at`` tells two of these objects from one that has two names.

Nothing is said here of an object that a test adds or changes and does not flush before a request: the client of 2.0
fails the test at once then, names the objects and says what to do.
"""

from __future__ import annotations

from dataclasses import astuple, dataclass
from functools import cached_property
from typing import TYPE_CHECKING

import libcst
import libcst.matchers as m

from kwik_migrate.convert import names
from kwik_migrate.convert.callables import Thing
from kwik_migrate.convert.codes import entry
from kwik_migrate.convert.inference import argument, is_none
from kwik_migrate.convert.loaded import MAX_NESTING
from kwik_migrate.convert.models import DYNAMIC, models_of
from kwik_migrate.convert.patches import code_of
from kwik_migrate.convert.scopes import Assigned, Derived, Received
from kwik_migrate.convert.tables import parameter_of
from kwik_migrate.convert.tests_graph import graph_of
from kwik_migrate.convert.uses import CallSite

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Sequence

    from kwik_migrate.convert.analysis import Analysis
    from kwik_migrate.convert.calls import CallEdge
    from kwik_migrate.convert.config import Config
    from kwik_migrate.convert.loaded import Cause
    from kwik_migrate.convert.scopes import Binding, RawFunction, Scope
    from kwik_migrate.convert.sites import Code, Site
    from kwik_migrate.convert.symbols import FunctionInfo
    from kwik_migrate.convert.tests_graph import Fixture
    from kwik_migrate.report import Entry

WITH_MODEL = frozenset({"create", "get", "get_if_exist", "update", "delete"})
"""The methods of ``AutoCRUD`` that give one object of the model."""

UNLOADED = "`{}` is read after a request, which unloads it: `{}` was bound before, and the session of the test holds it"
LOAD_AGAIN = (
    '`await session.refresh({}, ["{}"])` right before the read, with the session of the test; the target of a '
    "many-to-one relationship may still be in the session, and then the read works as it is"
)
GET_PERMISSIONS = "get them with a query: `await crud_users.get_permissions(user={}, context={})`"
"""For the property of a user, which reads two relationships: ``refresh`` cannot load it."""

Place = tuple[int, int]
Made = tuple[tuple[str, int, int], ...]
"""Where an object is made: the line and column of a call in a function, after those of the calls that lead there."""
START: Place = (0, 0)
"""Before the code of a test."""


def report(analysis: Analysis, config: Config) -> list[Entry]:  # noqa: ARG001
    """Return an entry for each attribute of an object that is read after a request, at the first read after that."""
    symbols = analysis.facts.symbols
    found: dict[tuple[str, str, str, Place], Entry] = {}
    reads = HeldReads(analysis)
    for site, name, request in reads.read():
        attribute, line = site.node.attr.value, symbols.span_of(site.module, site.node).line
        says, fix = UNLOADED.format(f"{name}.{attribute}", name), LOAD_AGAIN.format(name, attribute)
        fix = GET_PERMISSIONS.format(name, "...") if reads.is_property else fix
        one = entry("CV053", symbols.index.modules[site.module].path, line, says, fix)
        found.setdefault((site.caller, name, attribute, request), one)
    return [*found.values()]


@dataclass(frozen=True)
class Held:
    """An object that the session holds, with its ``model`` when that is known, or a tuple with ``items``."""

    model: str | None = None
    items: tuple[Held | None, ...] = ()

    @cached_property
    def depth(self) -> int | None:
        """How many tuples are inside each other, None when nothing in them is known, or they are too many."""
        if not self.items:
            return None if self.model is None else 0
        known = [one.depth for one in self.items if one is not None and one.depth is not None]
        inside = max(known, default=MAX_NESTING)
        return inside + 1 if inside < MAX_NESTING else None


class HeldReads:
    """Finds these reads in the tests of a converted project."""

    def __init__(self, analysis: Analysis) -> None:
        """Read the tests of ``analysis``."""
        self._analysis, self._graph = analysis, graph_of(analysis)
        self._symbols = analysis.facts.symbols
        self._models = models_of(self._symbols)
        self.is_property = False
        """Whether what was read last is a property of kwik that reads relationships."""
        self._reading: set[tuple[str, Scope]] = set()
        """The names that are followed to their values: one that leads to itself says nothing."""
        self._last_requests: dict[Scope, Place | None] = {}
        """The answers of ``_last_before_yield``, which many tests ask of the same fixture."""
        self._together: dict[tuple[Scope, ...], Held | None] = {}
        """The answers of ``_given_together``, by the functions that a call runs."""
        self._made: dict[tuple[libcst.BaseExpression, Scope, tuple[int | None, ...]], Made | None] = {}
        """The answers of ``made_at``."""

    def read(self) -> Iterator[tuple[Site[libcst.Attribute], str, Place]]:
        """Yield the reads in all modules, each with the name of the object and the end of the request before it."""
        for code in self._graph.clients.code.values():
            reads = [site for site in code.reads if not site.within and site.node.attr.value in self._unloaded]
            yield from self._read(code, reads) if reads else ()

    def is_loaded_again(self, function: FunctionInfo, cause: Cause, read: libcst.Attribute | libcst.Call) -> bool:
        """Tell whether a request between a call and a read in a function loads what is read: plain columns."""
        start = START if cause.function else self._span(function.module, cause.call)[1]
        end = self._span(function.module, read)[0]
        is_unloaded = isinstance(read, libcst.Attribute) and read.attr.value in self._unloaded
        requests = () if is_unloaded else self._requests.get(function.name, ())
        return any(start <= at <= end for at in requests)

    @cached_property
    def _sites(self) -> dict[libcst.Call, Site[libcst.Call]]:
        """The calls in the tests."""
        return {site.node: site for code in self._graph.clients.code.values() for site in code.calls}

    @cached_property
    def _unloaded(self) -> set[str]:
        """The names of the relationships and deferred columns, which a request does not load."""
        deferred = (*self._models.deferred, *names.KWIK_DEFERRED, *names.KWIK_PROPERTIES)
        return self._models.lazy_names.keys() | {attribute for _, attribute in deferred}

    @cached_property
    def _requests(self) -> dict[str, list[Place]]:
        """The end of each request that a function sends, by the function."""
        found: dict[str, list[Place]] = {}
        for site in (site for code in self._graph.clients.code.values() for site in code.calls):
            is_there = site.node in self._sending and _runs_there(site.within)
            if is_there and not self._analysis.is_in_left_test(site.caller):
                found.setdefault(site.caller, []).append(self._span(site.module, site.node)[1])
        return found

    def _read(
        self, code: Code, reads: Iterable[Site[libcst.Attribute]]
    ) -> Iterator[tuple[Site[libcst.Attribute], str, Place]]:
        written = {target for target, _ in code.stored}
        for site in reads:
            holder, (place, _) = site.node.value, self._span(site.module, site.node)
            before = [end for end in self._requests.get(site.caller, ()) if end <= place]
            self.is_property = False
            if not isinstance(holder, libcst.Name | libcst.Attribute) or site.node in written:
                continue
            if before or self._is_sent_by_fixture(site, holder):
                last = max(before, default=START)
                if self._is_held(site, holder, last, place):
                    yield site, code_of(holder), last

    def _is_sent_by_fixture(self, site: Site[libcst.Attribute], holder: libcst.Name | libcst.Attribute) -> bool:
        """Tell whether a fixture of a test sends a request when an object is there: it sets it, or requests it."""
        functions = self._symbols.functions
        fixtures = self._graph.set_up_by(site.caller) if site.caller in functions else ()
        for name in (one.function for one in fixtures if one.function is not None):
            last = self._last_before_yield(functions[name])
            for one in self._bindings(holder, site.scope) if last is not None else ():
                source = one.source if isinstance(one, Derived) else one.value if isinstance(one, Assigned) else None
                if source is not None and one.scope is functions[name].scope:
                    if self._span(one.scope.module, source)[1] <= last:
                        return True
                elif isinstance(one, Received) or (isinstance(one, Derived) and one.scope is site.scope):
                    given = self._graph.behind(holder if source is None else source, site.scope)
                    if not self._graph.set_up_by(name).isdisjoint(given):
                        return True
        return False

    def _last_before_yield(self, function: FunctionInfo) -> Place | None:
        """Return the end of the last request that a fixture sends before the test runs, None without one."""
        if function.scope in self._last_requests:
            return self._last_requests[function.scope]
        raw = self._symbols.raw_functions[function.scope]
        inside = {one for inner in m.findall(raw.node.body, m.FunctionDef()) for one in m.findall(inner, m.Yield())}
        yields = [one for one in m.findall(raw.node.body, m.Yield()) if one not in inside]
        starts = [self._span(function.module, one)[0] for one in yields]
        found = [at for at in self._requests.get(function.name, ()) if all(at <= start for start in starts)]
        last = self._last_requests[function.scope] = max(found, default=None)
        return last

    @cached_property
    def _sending(self) -> set[libcst.CSTNode]:
        """The calls that send a request, themselves or through the functions that they run."""
        callers: dict[str, list[CallEdge]] = {}
        for edge in self._analysis.facts.graph.edges:
            if _runs_there(edge.within):
                callers.setdefault(edge.callee, []).append(edge)
        sites = [site for code in self._graph.clients.code.values() for site in code.calls]
        found: set[libcst.CSTNode] = {*self._graph.clients.responses}
        pending = [site.caller for site in sites if site.node in found and _runs_there(site.within)]
        seen: set[str] = set()
        while pending:
            function = pending.pop()
            edges = () if function in seen else callers.get(function, ())
            seen.add(function)
            found.update(edge.node for edge in edges)
            pending += [edge.caller for edge in edges]
        return found

    def _span(self, module: str, node: libcst.CSTNode) -> tuple[Place, Place]:
        span = self._symbols.span_of(module, node)
        return (span.line, span.column), (span.end_line, span.end_column)

    # -- the object --------------------------------------------------------------------------------------------

    def _is_held(
        self, site: Site[libcst.Attribute], holder: libcst.Name | libcst.Attribute, request: Place, read: Place
    ) -> bool:
        """Tell whether the session holds what a name or attribute has since before a request, and nothing loads it."""
        name, found = code_of(holder), list[tuple[Place, Place, Assigned | Received]]()
        bindings = () if self._is_loaded(site, name, request, read) else self._bindings(holder, site.scope)
        for binding in bindings:
            for one in self._items(binding):
                value = one.value if isinstance(one, Assigned) else None
                if value is None and not isinstance(one, Received):
                    return False
                made = bound = START
                if value is not None and one.scope is site.scope:
                    made = bound = self._span(site.module, value)[1]
                elif isinstance(binding, Derived) and binding.scope is site.scope:
                    # The object is there before the test, which takes it out of the tuple of a fixture later.
                    bound = self._span(site.module, binding.source)[1]
                if bound <= read:
                    found.append((bound, made, one))
        last = max((bound for bound, *_ in found), default=START)
        latest = [(made, one) for bound, made, one in found if bound == last]
        return bool(latest) and all(
            made <= request and self._gives_held_object(one, holder, site) for made, one in latest
        )

    def _bindings(self, holder: libcst.Name | libcst.Attribute, scope: Scope) -> Sequence[Binding]:
        """Return what gives a variable of a function, or an attribute of an object of a known class, its value."""
        if isinstance(holder, libcst.Name):
            binder, bindings = self._symbols.possible_bindings(holder.value, scope)
            return bindings if binder is scope else ()
        cls = self._symbols.type_of(holder.value, scope)
        given = () if cls is None else self._symbols.attribute_bindings(cls, holder.attr.value)
        return [
            one for one, _ in given if not isinstance(one, Assigned) or not (one.value is None or is_none(one.value))
        ]

    def _items(self, binding: Binding) -> Sequence[Binding]:
        """Return what is assigned to the name of an item of a tuple, also of one that a fixture gives."""
        one, symbols = as_assigned(binding), self._symbols
        if not isinstance(one, Derived) or not isinstance(one.source, libcst.Name):
            return [one]
        functions = [fixture and fixture.function for fixture in self._graph.behind(one.source, one.scope)]
        if None in functions:
            return [one]
        return [
            as_assigned(Derived(value, raw.scope, one.path))
            for function in functions
            for raw in symbols.definitions_of(function or "")
            for value in _given_by(raw)
        ] or [one]

    def _gives_held_object(
        self, binding: Assigned | Received, holder: libcst.Name | libcst.Attribute, site: Site[libcst.Attribute]
    ) -> bool:
        """Tell whether what a name or attribute gets is an object that the session holds, with what is read of it."""
        found, attribute = self._held_by(binding, holder, site.scope), site.node.attr.value
        return all(
            one is not None and not one.items and (one.model is None or self._is_unloaded(one.model, attribute))
            for one in found
        )

    def held(self, value: libcst.BaseExpression, scope: Scope, variable: str | None = None) -> Held | None:
        """
        Return the object of the session that an expression in a test gives, or a tuple with some; None for others.

        ``variable`` is what the value is assigned to: a function may add it to the session by that name.
        """
        match value:
            case libcst.Await(expression=inner):
                found = self.held(inner, scope, variable)
                # The class that a coroutine function gives is that of the ``await``, and not that of the call.
                is_open = found is not None and found.model is None and not found.items
                return Held(self._symbols.type_of(value, scope)) if is_open else found
            case libcst.Tuple(elements=elements) if not any(isinstance(one, libcst.StarredElement) for one in elements):
                return Held(items=tuple(self.held(one.value, scope) for one in elements))
            case libcst.Subscript(
                value=inner, slice=[libcst.SubscriptElement(slice=libcst.Index(value=libcst.Integer() as index))]
            ):
                found, place = self.held(inner, scope), index.evaluated_value
                return found.items[place] if found is not None and place < len(found.items) else None
            case libcst.Name() | libcst.Attribute():
                return self._held_under(value, scope)
            case libcst.Call() if value not in self._graph.clients.responses:
                return self._given_together(value, scope) or self._given_alone(value, scope, variable)
        return None

    def _given_alone(self, call: libcst.Call, scope: Scope, variable: str | None) -> Held | None:
        """Return the object that a call gives: one that it makes, and that is added, or one that it is awaited for."""
        if self._symbols.resolve(call.func, scope) in self._symbols.classes:
            is_held = variable is not None and self._is_added(variable, scope)
        else:
            place = CallSite(scope.module, *astuple(self._symbols.span_of(scope.module, call)))
            is_held = place in self._analysis.await_sites or call in self._analysis.facts.graph.code.awaited
        return Held(self._model_of(call, scope)) if is_held else None

    def _given_together(self, call: libcst.Call, scope: Scope) -> Held | None:
        """Return the tuple that a function of the project gives wherever it returns, None for any other call."""
        symbols, name = self._symbols, self._graph.calls.get(call, "")
        functions = symbols.definitions_of(name) or symbols.definitions_behind(call.func, scope)
        values = [(value, raw.scope) for raw in functions for value in raw.returned]
        if not values or not all(isinstance(value, libcst.Tuple) for value, _ in values):
            return None
        key = tuple(raw.scope for raw in functions)
        if key not in self._together:
            self._together[key] = None  # one that gives on what it gives itself says nothing
            self._together[key] = _same([self.held(*one) for one in values])
        return self._together[key]

    def made_at(self, value: libcst.BaseExpression, scope: Scope, path: tuple[int | None, ...] = ()) -> Made | None:
        """
        Return the place that makes the object which an expression in a test gives, None when it may be any object.

        ``path`` leads to the object in a tuple. A function makes one at each place that calls it, so that place comes
        before the one in the function. Two objects with two places are not the same, whatever names they have, unless
        one place is the end of the other: an attribute has what a method made, and does not tell which call that was.
        """
        if len(path) > MAX_NESTING:
            return None  # a circle that takes an item in each round
        key = (value, scope, path)
        if key not in self._made:
            self._made[key] = None  # what leads to itself has no such place
            self._made[key] = self._find_made(value, scope, path)
        return self._made[key]

    def _find_made(self, value: libcst.BaseExpression, scope: Scope, path: tuple[int | None, ...]) -> Made | None:
        match value:
            case libcst.Await(expression=inner):
                return self.made_at(inner, scope, path)
            case libcst.Tuple(elements=elements) if path and path[0] is not None and path[0] < len(elements):
                is_open = any(isinstance(one, libcst.StarredElement) for one in elements)
                return None if is_open else self.made_at(elements[path[0]].value, scope, path[1:])
            case libcst.Subscript(
                value=inner, slice=[libcst.SubscriptElement(slice=libcst.Index(value=libcst.Integer() as index))]
            ):
                return self.made_at(inner, scope, (index.evaluated_value, *path))
            case libcst.Name() | libcst.Attribute():
                return self._made_under(value, scope, path)
            case libcst.Call():
                return self._made_by(value, scope, path)
        return None

    def _made_under(
        self, holder: libcst.Name | libcst.Attribute, scope: Scope, path: tuple[int | None, ...]
    ) -> Made | None:
        """Return the same for what a name or an attribute has that is bound once."""
        match self._bound(holder, scope):
            case [Assigned(value=value, scope=at)] if value is not None:
                return self.made_at(value, at, path)
            case [Derived(source=source, scope=at, path=inner, is_rest=False)]:
                return self.made_at(source, at, (*inner, *path))
            case [Received()]:
                found: set[Made | None] = set()
                for fixture in self._graph.behind(holder, scope):
                    raws = self._symbols.definitions_of((fixture and fixture.function) or "")
                    found |= {self.made_at(one, raw.scope, path) for raw in raws for one in _given_by(raw)} or {None}
                return _only(found)
        return None

    def _made_by(self, call: libcst.Call, scope: Scope, path: tuple[int | None, ...]) -> Made | None:
        """Return the same for what a call gives: of a model, of ``create``, of a factory of kwik or of a function."""
        symbols, func, name = self._symbols, call.func, self._graph.calls.get(call, "")
        here = (scope.name, *self._span(scope.module, call)[0])
        functions = symbols.definitions_of(name) or symbols.definitions_behind(func, scope)
        crud = symbols.type_of(func.value, scope) if isinstance(func, libcst.Attribute) else None
        is_created = self._models.is_crud(crud) and libcst.ensure_type(func, libcst.Attribute).attr.value == "create"
        is_model = self._models.is_mapped(symbols.resolve(func, scope) or "")
        if name in symbols.manifest.fixtures or is_model or (is_created and not functions):
            return None if path else (here,)
        found: set[Made | None] = set()
        for raw in functions:
            for value in raw.returned:
                if (given := _argument_for(value, raw, call)) is not None:
                    found.add(self.made_at(given, scope, path))
                    continue
                made = self.made_at(value, raw.scope, path)
                # What an attribute has may be there since another call.
                is_new = made is not None and made[0][0] == raw.scope.name and not isinstance(value, libcst.Attribute)
                found.add((here, *made) if is_new else made)
        return _only(found)

    def _bound(self, holder: libcst.Name | libcst.Attribute, scope: Scope) -> Sequence[Binding]:
        """Return what gives a name of any function around its value, or an attribute."""
        if isinstance(holder, libcst.Name):
            return self._symbols.possible_bindings(holder.value, scope)[1]
        return self._bindings(holder, scope)

    def _held_under(self, holder: libcst.Name | libcst.Attribute, scope: Scope) -> Held | None:
        """Return the object that a name has, whatever function binds it, or an attribute."""
        bindings = self._bound(holder, scope)
        bindings = [] if isinstance(holder, libcst.Name) and len(bindings) > 1 else bindings
        if (key := (code_of(holder), scope)) in self._reading:
            return None
        self._reading.add(key)
        items = [one for binding in bindings for one in self._items(binding)]
        found = [held for one in items for held in self._held_by(one, holder, scope)]
        self._reading.discard(key)
        return _same(found)

    def _held_by(self, binding: Binding, holder: libcst.Name | libcst.Attribute, scope: Scope) -> Sequence[Held | None]:
        """Return the objects that a binding may give to a name or attribute, one for each fixture that may fill it."""
        if isinstance(binding, Assigned) and binding.value is not None:
            return [self.held(binding.value, binding.scope, code_of(holder))]
        fixtures = self._graph.behind(holder, scope) if isinstance(binding, Received) else ()
        return [self._held_fixture(one) for one in fixtures] or [None]

    def _held_fixture(self, fixture: Fixture | None) -> Held | None:
        """Return the object of the session that a fixture gives."""
        if fixture is None or fixture.function is None or not self._graph.awaits(fixture):
            return None
        raw = self._symbols.raw_functions[self._symbols.functions[fixture.function].scope]
        return _same([self.held(value, raw.scope) for value in _given_by(raw)])

    def _is_added(self, variable: str, scope: Scope) -> bool:
        """Tell whether a function adds what a variable or an attribute has to a session."""
        added = m.Call(
            func=m.Attribute(attr=m.Name(value="add") | m.Name(value="add_all")),
            args=[m.Arg(value=m.MatchIfTrue(lambda node: any(code_of(one) == variable for one in _names_in(node))))],
        )
        raw = self._symbols.raw_functions.get(scope)
        return raw is not None and bool(m.findall(raw.node.body, added))

    def _is_loaded(self, site: Site[libcst.Attribute], variable: str, request: Place, read: Place) -> bool:
        """Tell whether ``session.refresh(x, ["attribute"])`` between a request and a read loads it."""
        raw = self._symbols.raw_functions.get(site.scope)
        calls = [] if raw is None else m.findall(raw.node.body, m.Call(func=m.Attribute(attr=m.Name(value="refresh"))))
        for call in calls:
            if not isinstance(call, libcst.Call) or not request <= self._span(site.module, call)[0] < read:
                continue
            given, listed = argument(call, 0, "instance"), argument(call, 1, "attribute_names")
            loads = listed is not None and bool(
                m.findall(listed, m.SimpleString(value=m.MatchIfTrue(lambda text: text[1:-1] == site.node.attr.value)))
            )
            if given is not None and code_of(given) == variable and loads:
                return True
        return False

    # -- the models --------------------------------------------------------------------------------------------

    def _model_of(self, call: libcst.Call, scope: Scope) -> str | None:
        """Return the model of the object that a call gives, None when it is not known."""
        symbols, func = self._symbols, call.func
        if (of_kwik := symbols.manifest.fixtures.get(self._graph.calls.get(call, ""))) is not None:
            return of_kwik.value_type
        if (type_ := symbols.type_of(call, scope)) is not None:
            return type_
        crud = symbols.type_of(func.value, scope) if isinstance(func, libcst.Attribute) else None
        if crud is not None and self._models.is_crud(crud):
            return self._models.model_of(crud) if func.attr.value in WITH_MODEL else None
        match self._graph.things(call, scope):  # what a factory of the project makes, itself or with a CRUD class
            case [Thing(kind="instance", name=cls)] if self._models.is_mapped(cls):
                return cls
            case [Thing(kind="made")]:
                made = self._graph.clients.made_behind(call, scope) - {call}
                found = {self._model_of(one, self._sites[one].scope) for one in made if one in self._sites}
                return found.pop() if len(found) == len(made) == 1 else None
        return None

    def _is_unloaded(self, model: str, attribute: str) -> bool:
        """Tell whether a request unloads an attribute of a model: a relationship or a deferred column."""
        first, *others = self._models.reads(model, attribute)
        self.is_property = bool(others)
        return self._models.is_deferred(model, first) or self._models.lazy(model, first) not in {None, DYNAMIC}


def _same(found: Sequence[Held | None]) -> Held | None:
    """Return the object that several values are: one without a class where they differ, None where one is no object."""
    if not found or None in found:
        return None
    return found[0] if all(one == found[0] for one in found) else Held()


def _only[Found](found: set[Found | None]) -> Found | None:
    """Return the one that is found, None when there are several, or none."""
    return next(iter(found)) if len(found) == 1 else None


def _given_by(fixture: RawFunction) -> Sequence[libcst.BaseExpression]:
    """Return what a fixture gives a test."""
    return fixture.yielded if fixture.is_generator else fixture.returned


def _argument_for(
    value: libcst.BaseExpression, function: RawFunction, call: libcst.Call
) -> libcst.BaseExpression | None:
    """Return the argument that a call gives a function where that returns its parameter, as it got it."""
    name = value.value if isinstance(value, libcst.Name) else ""
    if function.scope.receiver is not None or len(function.scope.bindings.get(name, ())) != 1:
        return None
    given = (arg.value for arg in call.args)
    return next((one for one in given if parameter_of(function, call, one, is_bound=False) == name), None)


def _runs_there(within: Iterable[libcst.BaseExpression]) -> bool:
    """Tell whether code in these lambdas and comprehensions runs where it is written."""
    return not any(isinstance(one, libcst.Lambda | libcst.GeneratorExp) for one in within)


def as_assigned(binding: Binding) -> Binding:
    """Return an item of a tuple that is written out where it is unpacked as what is assigned to the name for it."""
    if not isinstance(binding, Derived) or not binding.path:
        return binding
    value = binding.source
    for index in binding.path:
        elements = value.elements if isinstance(value, libcst.Tuple | libcst.List) else ()
        if index is None or any(isinstance(one, libcst.StarredElement) for one in elements) or index >= len(elements):
            return binding
        value = elements[index].value
    return Assigned(value, binding.scope)


def _names_in(node: libcst.CSTNode) -> Sequence[libcst.CSTNode]:
    return m.findall(node, m.Name() | m.Attribute())
