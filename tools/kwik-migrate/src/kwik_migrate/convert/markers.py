"""
The functions that a ``Depends(...)`` was given, and the calls that the code of an application makes of them.

FastAPI awaits a dependency that becomes a coroutine function. Whoever else calls the function gets the coroutine, and
the source of such a call does not name the function: ``limit("user").dependency(request)``, where ``limit`` is a
function of the project that gives a ``Depends``. ``MarkerReader`` reads what ``Depends`` or ``Security`` was given out
of it, in the application and in the tests, whose fixtures ``tests_graph`` adds. A ``Depends`` may also be one of kwik,
whose functions are coroutines in 2.0: ``has_permission("a")`` gives one, and ``current_user`` and the other
``Annotated`` names have one, which code reads as ``current_user.__metadata__[0]`` or ``get_args(current_user)[1]``.

``find_given_calls`` has the calls in the application, with what they run:

- for certain, when one function is all that a marker may have: made there, by functions of the project, or kept in a
  variable, a parameter or an attribute, of which each value in sight counts, also one that a derived class has;
- perhaps, when the marker may have another function too, or comes out of a table or a loop. So does a call of what a
  function gives itself, as ``limit("user")(request)``, where an attribute, a parameter or a table has it: the graph of
  the calls has the others.

It also has the places that give the function of a marker to code that is not followed, also where the marker comes out
of a table or a loop. There is none for what a function gives itself. What the tests give a function says nothing of the
application, so the calls in the tests do not count.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, replace
from functools import cached_property
from typing import TYPE_CHECKING, override

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.callables import (
    MAX_FRAMES,
    UNKNOWN,
    CallableReader,
    LimitedReader,
    Passing,
    Thing,
)
from kwik_migrate.convert.calls import reference_to
from kwik_migrate.convert.inference import PROPERTIES, TYPING, argument
from kwik_migrate.convert.resolve import Resolved, _is_certain, resolve_call
from kwik_migrate.convert.scopes import Assigned, Defined, Derived, Received
from kwik_migrate.convert.tables import Tables
from kwik_migrate.convert.tables import Thing as Taken

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence

    from kwik_migrate.convert.callables import _Frame
    from kwik_migrate.convert.calls import CallGraph, ValueReference
    from kwik_migrate.convert.scopes import Binding, RawFunction, Scope
    from kwik_migrate.convert.sites import Code, Site, Use
    from kwik_migrate.convert.symbols import SymbolIndex

DEPENDENCY = "dependency"
"""The attribute of ``Depends(...)`` with the function that it was given."""
METADATA = "__metadata__"
GET_ARGS = frozenset(f"{module}.get_args" for module in TYPING)
"""What gives the parts of an ``Annotated`` type, besides its attribute ``METADATA``."""
MARKER = Thing("made", "fastapi.Depends")
"""What stands for a ``Depends(...)`` while its function is looked for."""
KEEPING = frozenset(f"builtins.{name}" for name in ("classmethod", "dict", "setattr", "staticmethod"))
"""The functions of Python that keep what they are given, or give it back in another object; the others look at it."""


class MarkerReader(CallableReader):
    """Finds what expressions stand for, also ``marker.dependency``: what the ``Depends(...)`` was given."""

    def __init__(self, symbols: SymbolIndex, graph: CallGraph) -> None:
        """Answer for the expressions in the code of a graph, with the callers of its functions."""
        super().__init__(symbols, graph.code, graph.callers)
        self.symbols = symbols
        self.is_through = False
        """Whether what was read last goes through a marker."""
        self._untyped: libcst.BaseExpression | None = None
        """The expression whose own value is wanted, and not the class of it."""
        self._markers: list[tuple[libcst.BaseExpression | Thing, Scope, tuple[_Frame, ...]]] | None = None
        """What the ``Depends(...)`` were given that were met while one is looked for."""

    def things(self, expression: libcst.BaseExpression, scope: Scope) -> list[Thing]:
        """Return everything an expression may stand for, and tell in ``is_through`` whether a marker gives it."""
        self.is_through = False
        return self.read(expression, scope)

    def takes(self, function: RawFunction, passing: Passing, arg: libcst.Arg) -> bool:
        """Tell whether a function gets an argument of a call as one of its parameters, and not in ``*`` or ``**``."""
        args = [] if passing.call is None else passing.call.args
        before = args[: next((place for place, one in enumerate(args) if one is arg), 0)]
        if arg.star or any(one.star for one in before):
            return False
        if arg.keyword is not None:
            named = [param.name.value for kind, param in function.parameters if not kind.startswith("var_")]
            return arg.keyword.value in named
        place = len(before) + self._skipped(function, passing)
        kinds = [kind for kind, _ in function.parameters]
        return place < len(kinds) and kinds[: place + 1].count("var_positional") == 0 and kinds[place] != "keyword_only"

    def function_of(self, thing: Thing) -> str | None:
        """Return the function of the project that a call of a thing runs."""
        name: str | None = thing.name if thing.kind == "function" else None
        if thing.kind == "instance" and thing.name in self.symbols.classes:
            name = self.symbols.find_method(thing.name, "__call__")
        return name if name in self.symbols.functions else None

    def coroutine_of_kwik(self, thing: Thing) -> str | None:
        """Return the coroutine function of kwik that a call of a thing runs."""
        is_coroutine = thing.kind == "outside" and self.symbols.manifest.is_coroutine(thing.name)
        return self.symbols.canonical(thing.name) if is_coroutine else None

    def runs(self, thing: Thing) -> str | None:
        """Return the function of the project or of kwik that a call of a thing runs, also a generator of kwik."""
        if thing.kind == "outside" and (name := self.symbols.canonical(thing.name)) in names.SESSION_GENERATORS:
            return name
        return self.function_of(thing) or self.coroutine_of_kwik(thing)

    @override
    def _read(
        self, expression: libcst.BaseExpression, scope: Scope, frames: tuple[_Frame, ...], seen: set[object]
    ) -> list[Thing]:
        match expression:
            case libcst.Attribute(value=marker, attr=libcst.Name(value=method)) if (
                method == DEPENDENCY and self._markers is None  # no marker is what another one was given
            ):
                # Each call of a function has a frame of its own, so a marker that is made of itself is known by them.
                key = expression, tuple(frame.passing.call for frame in frames)
                if key in seen:
                    return []
                seen.add(key)
                if (found := self._given_to_marker(marker, scope, frames, seen)) is not None:
                    return found
            case libcst.Subscript(value=value) if self._markers is not None and self._note_metadata(value, scope, seen):
                return [MARKER]  # what is asked for its ``dependency`` is no other part of the annotation
        return super()._read(expression, scope, frames, seen)

    def _note_metadata(self, parts: libcst.BaseExpression, scope: Scope, seen: set[object]) -> bool:
        """Note the ``Depends`` in ``alias.__metadata__`` or ``get_args(alias)``, and tell whether there is one."""
        match parts:
            case libcst.Attribute(value=alias, attr=libcst.Name(value=attribute)) if attribute == METADATA:
                pass
            case libcst.Call(func=func, args=[libcst.Arg(value=alias, star="")]) if (
                self.symbols.resolve(func, scope) in GET_ARGS
            ):
                pass
            case _:
                return False
        noted, outer = [], self._markers
        for one, at in self._marked(alias, scope):
            self._markers = []
            things = [MARKER] if isinstance(one, Thing) else self._read(one, at, (), {*seen})
            if things and all(thing == MARKER for thing in things):
                noted += [(one, at, ())] if isinstance(one, Thing) else self._markers
        self._markers = [*(outer or ()), *noted]
        return bool(noted)

    def _marked(self, alias: libcst.BaseExpression, scope: Scope) -> list[tuple[libcst.BaseExpression | Thing, Scope]]:
        """Return what an ``Annotated`` type has besides the type; of one of kwik, the function of its ``Depends``."""
        node, at = alias, scope
        for _ in range(MAX_FRAMES):  # an alias may be another name for one
            name = self.symbols.canonical(self.symbols.resolve(node, at) or "")
            if name in names.MARKED_BY_KWIK:
                return [(Thing("outside", names.MARKED_BY_KWIK[name]), at)]
            match self.symbols.variable_bindings(name):
                case [Assigned(value=libcst.Name() | libcst.Attribute() as value, scope=evaluated)]:
                    node, at = value, evaluated
                case _:
                    break
        return [*self.symbols.annotation_metadata(alias, scope)]

    def _given_to_marker(
        self, marker: libcst.BaseExpression, scope: Scope, frames: tuple[_Frame, ...], seen: set[object]
    ) -> list[Thing] | None:
        """Return what ``Depends(...)`` was given, None when an expression may be something else than that."""
        outer, self._markers = self._markers, []
        things, given = self._read(marker, scope, frames, {*seen}), self._markers
        self._markers = outer
        if not things or any(one != MARKER for one in things):
            return None
        self.is_through = True
        return [
            thing
            for value, at, inside in given
            for thing in ([value] if isinstance(value, Thing) else self._read(value, at, inside, seen))
        ]

    def _wants_value(self) -> bool:
        """Tell whether what gives a value is looked for, whatever its annotation says."""
        return self._markers is not None

    @override
    def _reference(
        self,
        expression: libcst.Name | libcst.Attribute,
        scope: Scope,
        frames: tuple[_Frame, ...],
        seen: set[object],
    ) -> list[Thing]:
        self._untyped = expression if self._wants_value() else None
        return super()._reference(expression, scope, frames, seen)

    @override
    def _type(self, expression: libcst.BaseExpression, scope: Scope) -> str | None:
        return None if expression is self._untyped else super()._type(expression, scope)

    @override
    def _result(self, call: libcst.Call, scope: Scope, frames: tuple[_Frame, ...], seen: set[object]) -> list[Thing]:
        if self._markers is not None and self.symbols.resolve(call.func, scope) in names.DEPENDENCY_MARKERS:
            given = argument(call, 0, DEPENDENCY)
            self._markers += [] if given is None else [(given, scope, frames)]
            return [UNKNOWN if given is None else MARKER]
        self._untyped = call if self._wants_value() else None  # a function may give back a marker
        return super()._result(call, scope, frames, seen)

    @override
    def _called(self, callee: Thing, passing: Passing, frames: tuple[_Frame, ...], seen: set[object]) -> list[Thing]:
        function = names.GIVE_MARKERS.get(self.symbols.canonical(callee.name)) if callee.kind == "outside" else None
        if self._markers is None or function is None:
            return super()._called(callee, passing, frames, seen)
        self._markers.append((Thing("outside", function), passing.scope, frames))
        return [MARKER]

    @override
    def _bound(self, binding: Binding, frames: tuple[_Frame, ...], seen: set[object]) -> Iterable[Thing]:
        if (
            isinstance(binding, Derived)
            and self._markers is not None
            and self._note_metadata(binding.source, binding.scope, seen)
        ):
            return [MARKER]
        return super()._bound(binding, frames, seen)


class MarkerTables(Tables):
    """Finds what tables and loops give, for the markers in them."""

    def __init__(self, symbols: SymbolIndex, graph: CallGraph) -> None:
        """Read the tables in the code of a graph; what a function does with what it gets is of no interest here."""
        super().__init__(symbols, graph, lambda *_: None)

    def markers(self, node: libcst.BaseExpression, scope: Scope) -> Iterator[Taken]:
        """Yield what may give a ``Depends(...)``: names and calls, also of what is called out of a table."""
        for one in self._read(node, scope):
            yield one
            if isinstance(one.node, libcst.Call):
                # What it is given is of another scope, and seldom says which function the marker has.
                yield from (
                    Taken(libcst.Call(other.node), other.scope) for other in self._read(one.node.func, one.scope)
                )

    def functions(
        self, markers: Sequence[tuple[libcst.BaseExpression, Scope]], reader: MarkerReader
    ) -> dict[str, None]:
        """Return the functions that the markers have which some expressions take out of a table."""
        found = dict[str, None]()
        for one in (one for marker, scope in markers for one in self.markers(marker, scope)):
            things = reader.things(libcst.Attribute(one.node, libcst.Name(DEPENDENCY)), one.scope)
            found |= dict.fromkeys(filter(None, map(reader.runs, things)))
        return found


def markers_behind(
    func: libcst.BaseExpression, scope: Scope, symbols: SymbolIndex
) -> Iterator[tuple[libcst.BaseExpression, Scope]]:
    """Yield the markers whose ``.dependency`` a call runs, read there or for a variable."""
    match func:
        case libcst.Attribute(value=marker, attr=libcst.Name(value=method)) if method == DEPENDENCY:
            yield marker, scope
        case libcst.Name(value=name):
            for one in symbols.possible_bindings(name, scope)[1]:
                if isinstance(one, Assigned) and isinstance(one.value, libcst.Attribute):
                    yield from markers_behind(one.value, one.scope, symbols)


def functions_of_kwik(symbols: SymbolIndex, code: Code) -> frozenset[str]:
    """
    Return the functions of kwik that the markers of an application have, whatever it does with them.

    These are the ones that it gives to ``Depends`` or that ``has_permission`` gives, and those of the ``Annotated``
    names that it uses for something else than an annotation.
    """
    found = set[str]()
    for site in code.calls:
        name = symbols.canonical(symbols.resolve(site.node.func, site.scope) or "")
        if site.module in symbols.test_modules or site.is_quoted:
            continue
        found |= {names.GIVE_MARKERS[name]} if name in names.GIVE_MARKERS else set()
        if name in names.DEPENDENCY_MARKERS and (given := argument(site.node, 0, DEPENDENCY)) is not None:
            function = symbols.canonical(symbols.resolve(given, site.scope) or "")
            found |= {function} if function in names.MARKED_BY_KWIK.values() else set()
    used = [(site.node, site) for site, _, _ in code.named]
    used += [(site.node.value, site) for site in code.reads if site.node.attr.value == METADATA]
    for node, site in used:
        if site.module not in symbols.test_modules:
            function = names.MARKED_BY_KWIK.get(symbols.canonical(symbols.resolve(node, site.scope) or ""))
            found |= set() if function is None else {function}
    return frozenset(found)


# -- in the application ----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class GivenCalls:
    """The calls in an application of what a marker or a factory gives, as ``fixpoint.FixtureCalls`` has them."""

    calls: Mapping[libcst.Call, str]
    unproven: Mapping[libcst.Call, tuple[str, ...]]
    passed_on: tuple[ValueReference, ...]


def find_given_calls(symbols: SymbolIndex, graph: CallGraph, without: Collection[str]) -> GivenCalls:
    """Find these calls in the modules of a project, but for those ``without``: the tests and what has fixtures."""
    return _Finder(symbols, graph, without).find()


class _Reader(MarkerReader, LimitedReader):
    """
    Reads the application, where a class may have another value for an attribute than the class of the object.

    What is written to an attribute from outside of its class counts as well. It follows an expression only so far.
    """

    def __init__(self, symbols: SymbolIndex, graph: CallGraph) -> None:
        super().__init__(symbols, graph)
        self.is_made = False
        """Whether what was read last goes through what a function gives."""
        self._overrides = graph.overrides
        # Whoever gets such a function may give it other arguments than the calls in sight do.
        self._has_others = frozenset(one.function for one in graph.references).__contains__
        self._stored: defaultdict[str, list[tuple[libcst.Attribute, Site[libcst.BaseExpression]]]] = defaultdict(list)
        for target, value in graph.code.stored:
            if isinstance(target, libcst.Attribute):
                self._stored[target.attr.value].append((target, value))

    @override
    def things(self, expression: libcst.BaseExpression, scope: Scope) -> list[Thing]:
        self.is_made = False
        return super().things(expression, scope)

    @override
    def _given(self, function: RawFunction, frames: tuple[_Frame, ...], seen: set[object]) -> list[Thing]:
        self.is_made = True
        return super()._given(function, frames, seen)

    @override
    def _result(self, call: libcst.Call, scope: Scope, frames: tuple[_Frame, ...], seen: set[object]) -> list[Thing]:
        if self.symbols.resolve(call.func, scope) == "builtins.staticmethod" and len(call.args) == 1:
            return self._read(call.args[0].value, scope, frames, seen)
        return super()._result(call, scope, frames, seen)

    @override
    def _reference(
        self,
        expression: libcst.Name | libcst.Attribute,
        scope: Scope,
        frames: tuple[_Frame, ...],
        seen: set[object],
    ) -> list[Thing]:
        found = super()._reference(expression, scope, frames, seen)
        if isinstance(expression, libcst.Name):
            return found
        name, cls = expression.attr.value, self.symbols.type_of(expression.value, scope)
        found += [
            Thing("function", other)
            for one in found
            if one.kind == "function" and one.name.endswith(f".{name}")
            for other in self._overrides.get(one.name, ())
        ]
        for other in self.symbols.family(cls) if cls in self.symbols.classes else ():
            for binding in self._attribute(other, name):
                found += self._bound(binding, frames, seen)
        for target, value in self._stored.get(name, ()):
            if target is not expression and self._may_be_same(target, value.scope, expression, scope):
                found += self._read(value.node, value.scope, (), seen)
        return found

    @override
    def _bound(self, binding: Binding, frames: tuple[_Frame, ...], seen: set[object]) -> Iterable[Thing]:
        functions, name = self.symbols.functions, binding.name if isinstance(binding, Defined) else ""
        if name in functions and not PROPERTIES.isdisjoint(functions[name].decorators):
            return [thing for raw in self.symbols.definitions_of(name) for thing in self._given(raw, frames, seen)]
        return super()._bound(binding, frames, seen)

    def _may_be_same(self, target: libcst.Attribute, at: Scope, read: libcst.Attribute, scope: Scope) -> bool:
        """Tell whether an attribute that is written may be one that is read, of a module or a class that is known."""
        symbols, known = self.symbols, self.symbols.type_of(read.value, scope)
        module, other = symbols.resolve(read.value, scope), symbols.resolve(target.value, at)
        if module in symbols.module_scopes or other in symbols.module_scopes:
            return module == other
        if known not in symbols.classes:
            return False
        written = symbols.type_of(target.value, at)
        return written is None or written in symbols.family(known) or known in symbols.family(written)


class _Tables(MarkerTables):
    """Reads the application, where a function may also get what another one takes out of a table."""

    def __init__(self, symbols: SymbolIndex, graph: CallGraph, reader: _Reader) -> None:
        self._reader = reader
        super().__init__(symbols, graph)

    @override
    def _from_callers(self, function: RawFunction, position: int) -> frozenset[Taken]:
        given = (self._read(*one) for one in self._reader.passed(function, position))
        return super()._from_callers(function, position).union(*given)


class _Finder:
    """Finds the calls of what markers and factories give, and the places that give it away."""

    def __init__(self, symbols: SymbolIndex, graph: CallGraph, without: Collection[str]) -> None:
        tests = symbols.test_modules
        callers = {raw: [one for one in given if one.scope.module not in tests] for raw, given in graph.callers.items()}
        self._symbols, self._graph = symbols, replace(graph, callers=callers)
        self._reader = _Reader(symbols, self._graph)
        self._tables = _Tables(symbols, self._graph, self._reader)
        self._calls = [site for site in graph.code.calls if site.module not in without and not site.is_quoted]
        self._without = without
        self._known = {edge.node for edge in graph.edges if edge.kind in {"call", "unproven"}}
        """The calls of which the graph says what they may run."""
        self._passings: dict[libcst.Call, list[tuple[RawFunction, Passing]]] = {}
        """The functions that get the arguments of each call."""
        for raw, given in callers.items():
            for one in given:
                if one.call is not None:
                    self._passings.setdefault(one.call, []).append((raw, one))

    def find(self) -> GivenCalls:
        """Return what is found."""
        calls, unproven = dict[libcst.Call, str](), dict[libcst.Call, tuple[str, ...]]()
        in_tables: list[Site[libcst.Call]] = []
        for site in self._calls:
            if self._is_resolved(site):
                continue
            func, scope = self._symbols.callee(site.node.func, site.scope)
            things = self._reader.things(func, scope)
            functions = list(dict.fromkeys(filter(None, map(self._reader.runs, things))))
            is_through = self._reader.is_through
            if functions and is_through and self._is_certain(things, functions):
                calls[site.node] = functions[0]
            elif functions and (is_through or (self._reader.is_made and site.node not in self._known)):
                unproven[site.node] = tuple(functions)
                in_tables += [site] if UNKNOWN in things else []  # a table may have another one
            elif not functions and site.node not in self._known:
                in_tables.append(site)
        for node, others in self._out_of_tables(in_tables).items():
            unproven[node] = tuple(dict.fromkeys((*unproven.get(node, ()), *others)))
        return GivenCalls(calls, unproven, tuple(self._passed_on()))

    def _is_resolved(self, site: Site[libcst.Call]) -> bool:
        symbols = self._symbols
        found = resolve_call(
            site.node, module=site.module, function=site.owner, symbols=symbols, manifest=symbols.manifest
        )
        return isinstance(found, Resolved)

    def _is_certain(self, things: Sequence[Thing], functions: Sequence[str]) -> bool:
        """Tell whether a call runs one function, whatever happens, and gives what that one does; or some of kwik."""
        if all(map(self._reader.coroutine_of_kwik, things)):
            return True
        return (
            len(functions) == 1
            and all(self._reader.function_of(thing) for thing in things)
            and _is_certain(functions[0], self._symbols)
        )

    def _out_of_tables(self, sites: Sequence[Site[libcst.Call]]) -> dict[libcst.Call, tuple[str, ...]]:
        """Return the calls of what a table or a loop gives, each with the functions that it may run."""
        tables, reader = self._tables, self._reader
        found = dict[libcst.Call, tuple[str, ...]]()
        for site in sites:
            func, scope = self._symbols.callee(site.node.func, site.scope)
            functions = tables.functions(self._behind(func, scope), reader)
            for one in tables.markers(func, scope):
                things = reader.things(one.node, one.scope)
                if reader.is_made or reader.is_through:  # one that is named there has an entry where it is
                    functions |= dict.fromkeys(filter(None, map(reader.function_of, things)))
            if functions:
                found[site.node] = tuple(sorted(functions))
        return found

    def _behind(self, node: libcst.BaseExpression, scope: Scope) -> list[tuple[libcst.BaseExpression, Scope]]:
        """Return the markers whose ``.dependency`` an expression is, also where a parameter or an attribute has it."""
        symbols, found = self._symbols, [*markers_behind(node, scope, self._symbols)]
        match node:
            case libcst.Name(value=name):
                received = (one for one in symbols.possible_bindings(name, scope)[1] if isinstance(one, Received))
                found += [marker for one in received for marker in self._given_dependencies[one.function, one.position]]
            case libcst.Attribute(value=holder, attr=libcst.Name(value=name)) if name != DEPENDENCY:
                cls = symbols.type_of(holder, scope)
                for one, _ in symbols.attribute_bindings(cls, name) if cls in symbols.classes else ():
                    if isinstance(one, Assigned) and isinstance(one.value, libcst.Name):
                        found += self._behind(one.value, one.scope)
                    elif isinstance(one, Assigned) and one.value is not None:
                        found += markers_behind(one.value, one.scope, symbols)
        return found

    @cached_property
    def _given_dependencies(self) -> defaultdict[object, dict[tuple[libcst.BaseExpression, Scope], None]]:
        """The same for each parameter that a call in sight gives one, also from a parameter of the caller."""
        found: defaultdict[object, dict[tuple[libcst.BaseExpression, Scope], None]] = defaultdict(dict)
        pending: list[tuple[object, tuple[libcst.BaseExpression, Scope]]] = []
        leads_to: defaultdict[object, list[object]] = defaultdict(list)
        for parameter in ((raw, position) for raw in self._graph.callers for position in range(len(raw.parameters))):
            for node, scope in self._reader.passed(*parameter):
                pending += [(parameter, marker) for marker in markers_behind(node, scope, self._symbols)]
                name = node.value if isinstance(node, libcst.Name) else ""
                for binding in self._symbols.possible_bindings(name, scope)[1]:
                    if isinstance(binding, Received):
                        leads_to[binding.function, binding.position].append(parameter)
        for parameter, marker in pending:  # it grows
            if marker not in found[parameter]:
                found[parameter][marker] = None
                pending += [(other, marker) for other in leads_to[parameter]]
        return found

    # -- what is given away ------------------------------------------------------------------------------------

    def _passed_on(self) -> Iterator[ValueReference]:
        """Yield the places that give the function of a marker to something that is not followed, or keep it there."""
        code = self._graph.code
        items = [(site, "item", None) for site in code.reads if _is_item(site)]
        for site, use, call in (*code.named, *items):
            if use != "value" and site.module not in self._without and not self._is_followed(site, call):
                yield from self._leaving(site, use, call)
        for target, site in code.stored:
            if site.module not in self._without and not self._is_of_class(target, site.scope):
                yield from self._leaving(site, "value", None)

    def _leaving(
        self, site: Site[libcst.BaseExpression], use: Use, call: libcst.Call | None
    ) -> Iterator[ValueReference]:
        """Yield the functions that an expression takes out of a marker, which a table or a loop may have."""
        things = self._reader.things(site.node, site.scope)
        functions = dict.fromkeys(filter(None, map(self._reader.runs, things))) if self._reader.is_through else {}
        if not functions or UNKNOWN in things:
            functions |= self._tables.functions(self._behind(site.node, site.scope), self._reader)
        for function in functions:
            yield reference_to(function, site, use, call, self._graph.code, self._symbols)

    def _is_followed(self, site: Site[libcst.BaseExpression], call: libcst.Call | None) -> bool:
        """Tell whether what a call is given is followed into it, or only looked at there."""
        given: libcst.BaseExpression = site.node
        while call is not None:
            name = self._symbols.resolve(call.func, site.scope) or ""
            if name == names.PARTIAL and argument(call, 0) is given:
                given, call = call, self._graph.code.receivers.get(call)
                if call is None:
                    return True  # what calls the ``partial`` is read
                continue
            if name in names.DEPENDENCY_MARKERS:
                return True
            arg = next((arg for arg in call.args if arg.value is given), None)
            if arg is not None and (passings := self._passings.get(call)):
                return all(self._reader.takes(function, passing, arg) for function, passing in passings)
            return name.startswith("builtins.") and name not in names.SYNC_CONSUMERS | KEEPING
        return False

    def _is_of_class(self, target: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether an assignment is to an attribute of ``self``, which the methods of the class read."""
        match target:
            case libcst.Attribute(value=libcst.Name(value=name)):
                _, bindings = self._symbols.possible_bindings(name, scope)
                return any(isinstance(one, Received) and one.function.scope.self_name == name for one in bindings)
        return False


def _is_item(site: Site[libcst.Attribute]) -> bool:
    """Tell whether an attribute is what a comprehension puts in its table: ``code.named`` has no such names."""
    around = site.within[-1] if site.within else None
    return site.node in (getattr(around, "elt", None), getattr(around, "value", None))
