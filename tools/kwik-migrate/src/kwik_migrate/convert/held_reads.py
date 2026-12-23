"""
Reads in tests of what a request has unloaded: a relationship or deferred column of an object the session holds.

After each request kwik's client reads the columns of the objects that the session of the test holds again. A
relationship or deferred column that was loaded is unloaded then, unless its mapping loads it with the object, and
reading it would need a query that nothing awaits. An object counts when it was bound before a request, comes from
something that uses the session, and is read after the request in the same function. A call that leads to a request is
one too, and so is one that a fixture of the test sends once the object is there. The object may be an item of a tuple
that is written out where it is unpacked, or that a fixture gives, or in an attribute of an object of the tests, as
``setup`` sets them: then all that other functions give that attribute has to be such an object.

Nothing is said here of an object that a test adds or changes and does not flush before a request: the client of 2.0
fails the test at once then, names the objects and says what to do.
"""

from __future__ import annotations

from dataclasses import astuple
from functools import cached_property
from typing import TYPE_CHECKING

import libcst
import libcst.matchers as m

from kwik_migrate.convert import names
from kwik_migrate.convert.codes import entry
from kwik_migrate.convert.inference import argument, is_none
from kwik_migrate.convert.models import DYNAMIC, models_of
from kwik_migrate.convert.patches import code_of
from kwik_migrate.convert.scopes import Assigned, Derived, Received
from kwik_migrate.convert.tests_graph import graph_of
from kwik_migrate.convert.uses import CallSite

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Sequence

    from kwik_migrate.convert.analysis import Analysis
    from kwik_migrate.convert.calls import CallEdge
    from kwik_migrate.convert.config import Config
    from kwik_migrate.convert.scopes import Binding, Scope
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


class HeldReads:
    """Finds these reads in the tests of a converted project."""

    def __init__(self, analysis: Analysis) -> None:
        """Read the tests of ``analysis``."""
        self._analysis, self._graph = analysis, graph_of(analysis)
        self._symbols = analysis.facts.symbols
        self._models = models_of(self._symbols)
        self.is_property = False
        """Whether what was read last is a property of kwik that reads relationships."""

    def read(self) -> Iterator[tuple[Site[libcst.Attribute], str, Place]]:
        """Yield the reads in all modules, each with the name of the object and the end of the request before it."""
        for code in self._graph.clients.code.values():
            reads = [site for site in code.reads if not site.within and site.node.attr.value in self._unloaded]
            yield from self._read(code, reads) if reads else ()

    def is_loaded_again(self, function: FunctionInfo, cause: libcst.Call, read: libcst.Attribute) -> bool:
        """Tell whether a request between a call and a read in a function loads what is read: a plain column."""
        start, end = self._span(function.module, cause)[1], self._span(function.module, read)[0]
        requests = () if read.attr.value in self._unloaded else self._requests.get(function.name, ())
        return any(start <= at <= end for at in requests)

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
        raw = self._symbols.raw_functions[function.scope]
        inside = {one for inner in m.findall(raw.node.body, m.FunctionDef()) for one in m.findall(inner, m.Yield())}
        yields = [one for one in m.findall(raw.node.body, m.Yield()) if one not in inside]
        starts = [self._span(function.module, one)[0] for one in yields]
        found = [at for at in self._requests.get(function.name, ()) if all(at <= start for start in starts)]
        return max(found, default=None)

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
            for value in (raw.yielded if raw.is_generator else raw.returned)
        ] or [one]

    def _gives_held_object(
        self, binding: Assigned | Received, holder: libcst.Name | libcst.Attribute, site: Site[libcst.Attribute]
    ) -> bool:
        """Tell whether what a name or attribute gets is an object that the session holds."""
        attribute = site.node.attr.value
        if isinstance(binding, Assigned) and binding.value is not None:
            return self._gives_held(binding.value, binding.scope, attribute, code_of(holder))
        fixtures = self._graph.behind(holder, site.scope)
        return bool(fixtures) and all(self._is_held_fixture(one, attribute) for one in fixtures)

    def _is_held_fixture(self, fixture: Fixture | None, attribute: str) -> bool:
        """Tell whether a fixture gives an object that the session holds."""
        if fixture is None or fixture.function is None or not self._graph.awaits(fixture):
            return False
        raw = self._symbols.raw_functions[self._symbols.functions[fixture.function].scope]
        given = raw.yielded if raw.is_generator else raw.returned
        return bool(given) and all(self._gives_held(value, raw.scope, attribute, None) for value in given)

    def _gives_held(self, value: libcst.BaseExpression, scope: Scope, attribute: str, variable: str | None) -> bool:
        """Tell whether an expression gives an object of the session whose ``attribute`` a request unloads."""
        if isinstance(value, libcst.Await):
            value = value.expression
        if isinstance(value, libcst.Name):
            _, bindings = self._symbols.possible_bindings(value.value, scope)
            made = as_assigned(bindings[0]) if len(bindings) == 1 else None
            if isinstance(made, Assigned) and made.value is not None:
                return self._gives_held(made.value, made.scope, attribute, value.value)
            fixtures = self._graph.behind(value, scope) if isinstance(made, Received) else ()
            return bool(fixtures) and all(self._is_held_fixture(one, attribute) for one in fixtures)
        if not isinstance(value, libcst.Call) or value in self._graph.clients.responses:
            return False
        model = self._model_of(value, scope)
        if model is not None and not self._is_unloaded(model, attribute):
            return False
        if self._symbols.resolve(value.func, scope) in self._symbols.classes:
            return variable is not None and self._is_added(variable, scope)
        place = CallSite(scope.module, *astuple(self._symbols.span_of(scope.module, value)))
        return place in self._analysis.await_sites or value in self._analysis.facts.graph.code.awaited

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
        if not isinstance(func, libcst.Attribute) or func.attr.value not in WITH_MODEL:
            return None
        crud = symbols.type_of(func.value, scope)
        return self._models.model_of(crud) if crud is not None and self._models.is_crud(crud) else None

    def _is_unloaded(self, model: str, attribute: str) -> bool:
        """Tell whether a request unloads an attribute of a model: a relationship or a deferred column."""
        first, *others = self._models.reads(model, attribute)
        self.is_property = bool(others)
        return self._models.is_deferred(model, first) or self._models.lazy(model, first) not in {None, DYNAMIC}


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
