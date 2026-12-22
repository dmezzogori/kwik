"""
Reads in tests of what a request has unloaded: a relationship or deferred column of an object the session holds.

After each request kwik's client reads the columns of the objects that the session of the test holds again. A
relationship or deferred column that was loaded is unloaded then, unless its mapping loads it with the object, and
reading it would need a query that nothing awaits. An object counts when it was bound before a request, comes from
something that uses the session, and is read after the request in the same function. A call that leads to a request is
one too.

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
from kwik_migrate.convert.inference import argument
from kwik_migrate.convert.models import DYNAMIC, models_of
from kwik_migrate.convert.patches import is_covered
from kwik_migrate.convert.scopes import Assigned, Received
from kwik_migrate.convert.tests_graph import graph_of
from kwik_migrate.convert.uses import CallSite

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from kwik_migrate.convert.analysis import Analysis
    from kwik_migrate.convert.calls import CallEdge
    from kwik_migrate.convert.config import Config
    from kwik_migrate.convert.scopes import Binding, Scope
    from kwik_migrate.convert.sites import Code, Site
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


def report(analysis: Analysis, config: Config) -> list[Entry]:  # noqa: ARG001
    """Return an entry for each attribute of an object that is read after a request, at the first read after that."""
    symbols = analysis.facts.symbols
    found: dict[tuple[str, str, str, Place], Entry] = {}
    reads = _HeldReads(analysis)
    for site, name, request in reads.read():
        attribute, line = site.node.attr.value, symbols.span_of(site.module, site.node).line
        says, fix = UNLOADED.format(f"{name}.{attribute}", name), LOAD_AGAIN.format(name, attribute)
        fix = GET_PERMISSIONS.format(name, "...") if reads.is_property else fix
        one = entry("CV053", symbols.index.modules[site.module].path, line, says, fix)
        found.setdefault((site.caller, name, attribute, request), one)
    return [*found.values()]


def unloaded_reads(analysis: Analysis) -> set[libcst.Attribute]:
    """Return all these reads: to load the attribute after the request does for whatever else is wrong with them."""
    return {site.node for site, _, _ in _HeldReads(analysis).read()}


class _HeldReads:
    """Finds these reads in the tests of a converted project."""

    def __init__(self, analysis: Analysis) -> None:
        self._analysis, self._graph = analysis, graph_of(analysis)
        self._symbols = analysis.facts.symbols
        self._models = models_of(self._symbols)
        self.is_property = False
        """Whether what was read last is a property of kwik that reads relationships."""

    def read(self) -> Iterator[tuple[Site[libcst.Attribute], str, Place]]:
        """Yield the reads in all modules, each with the name of the object and the end of the request before it."""
        deferred = (*self._models.deferred, *names.KWIK_DEFERRED, *names.KWIK_PROPERTIES)
        lazy = self._models.lazy_names.keys() | {attribute for _, attribute in deferred}
        for code in self._graph.clients.code.values():
            reads = [site for site in code.reads if not site.within and site.node.attr.value in lazy]
            yield from self._read(code, reads) if reads else ()

    def _read(
        self, code: Code, reads: Iterable[Site[libcst.Attribute]]
    ) -> Iterator[tuple[Site[libcst.Attribute], str, Place]]:
        requests: dict[str, list[Place]] = {}
        for site in code.calls:
            if site.node in self._sending and _runs_there(site.within) and not is_covered(site.caller, self._analysis):
                requests.setdefault(site.caller, []).append(self._span(site.module, site.node)[1])
        written = {target for target, _ in code.stored}
        for site in reads:
            name, (place, _) = site.node.value, self._span(site.module, site.node)
            before = [end for end in requests.get(site.caller, ()) if end <= place]
            self.is_property = False
            if before and isinstance(name, libcst.Name) and site.node not in written:
                last = max(before)
                if self._is_held(site, name, last, place):
                    yield site, name.value, last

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

    def _is_held(self, site: Site[libcst.Attribute], name: libcst.Name, request: Place, read: Place) -> bool:
        """Tell whether the session holds what a name is bound to since before a request, and nothing loads it again."""
        binder, bindings = self._symbols.possible_bindings(name.value, site.scope)
        if binder is not site.scope or self._is_loaded(site, name.value, request, read):
            return False
        latest: tuple[Place, Binding] | None = None
        for binding in bindings:
            at = (0, 0)
            if isinstance(binding, Assigned) and binding.value is not None:
                _, at = self._span(site.module, binding.value)
            elif not isinstance(binding, Received):
                return False
            if at <= read and (latest is None or at >= latest[0]):
                latest = (at, binding)
        if latest is None or latest[0] > request:
            return False
        binding, attribute = latest[1], site.node.attr.value
        if isinstance(binding, Assigned) and binding.value is not None:
            return self._gives_held(binding.value, binding.scope, attribute, name.value)
        fixtures = self._graph.behind(name, site.scope)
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
            made = bindings[0] if len(bindings) == 1 else None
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
        """Tell whether a function adds what a variable holds to a session."""
        added = m.Call(
            func=m.Attribute(attr=m.Name(value="add") | m.Name(value="add_all")),
            args=[m.Arg(value=m.MatchIfTrue(lambda node: bool(m.findall(node, m.Name(value=variable)))))],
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
            if isinstance(given, libcst.Name) and given.value == variable and loads:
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
