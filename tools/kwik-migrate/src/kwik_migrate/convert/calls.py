"""
The calls between the functions of a project.

An edge is recorded wherever a function may be run, also where the resolver does not trust the call: its ``kind`` says
which. What it leads to is the static definition; ``overrides`` has what other classes of the family put in its place.
"""

from __future__ import annotations

from dataclasses import astuple, dataclass, field, replace
from typing import TYPE_CHECKING, Literal

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.callables import GIVEN_BACK, CallableReader, Passing, Thing
from kwik_migrate.convert.inference import PROPERTIES, argument, without_subscript
from kwik_migrate.convert.resolve import Resolved, resolve_call, run_sync_callback
from kwik_migrate.convert.several import SeveralClasses
from kwik_migrate.convert.sites import collect_code

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping, Sequence

    from kwik_migrate.convert.scopes import RawFunction
    from kwik_migrate.convert.sites import Code, Site, Use
    from kwik_migrate.convert.symbols import FunctionInfo, Span, SymbolIndex

EdgeKind = Literal["call", "unproven", "thread", "run_sync", "implicit"]
"""
How a function is run.

``call``: the resolver proves the target. ``unproven``: it does not, but the call may lead there. ``thread``: in another
thread, which calls it with the arguments it is given. ``run_sync``: with the sync session inside an async one.
``implicit``: without a call in the source, as for a property, a context manager or ``__post_init__``.
"""

CONSTRUCTORS = ("__init__", "__new__", "__post_init__")
MANAGERS = ("__enter__", "__exit__", "__aenter__", "__aexit__")


@dataclass(frozen=True)
class CallEdge:
    """
    A place where ``caller`` runs ``callee``.

    ``caller`` is the innermost function around the place, which a lambda or comprehension is a part of; for code
    outside functions, it is the class or the module. ``node`` is the call, or the expression that makes the call
    without being one. ``within`` has the lambdas and comprehensions around it, as in ``Site``: when there is any, the
    last one is the innermost code that runs it, and not the caller itself.
    """

    caller: str
    callee: str
    module: str
    span: Span
    kind: EdgeKind
    node: libcst.CSTNode = field(repr=False, compare=False)
    within: tuple[libcst.BaseExpression, ...] = field(default=(), repr=False, compare=False)


@dataclass(frozen=True)
class ValueReference:
    """
    A place in the body of ``holder`` that names a function without calling it.

    ``call`` is the call it is given to, for an ``argument``, and ``receiver`` the one that gets it once the calls of
    ``partial`` around it are left out: the ``node`` of the edge, when a thread or ``run_sync`` runs it. Decorators,
    annotations in quotes and properties, which are read and not named, are no references. The functions that are
    registered or run in a thread have one too.
    """

    function: str
    holder: str
    module: str
    span: Span
    use: Use
    node: libcst.BaseExpression = field(repr=False, compare=False)
    call: libcst.Call | None = field(default=None, repr=False, compare=False)
    receiver: libcst.Call | None = field(default=None, repr=False, compare=False)
    table: libcst.BaseExpression | None = field(default=None, repr=False, compare=False)
    """The outermost list, tuple, set or dictionary that it is in, also through a call such as ``Spec(handler=f)``."""
    within: tuple[libcst.BaseExpression, ...] = field(default=(), repr=False, compare=False)


@dataclass(frozen=True, eq=False)
class CallGraph:
    """The calls of a project."""

    edges: tuple[CallEdge, ...]
    """In the order of the source, module by module."""
    references: tuple[ValueReference, ...]
    """In the same order."""
    overrides: Mapping[str, tuple[str, ...]]
    """For each method, those that a class of the project has in its place."""
    wrappers: Mapping[str, tuple[str, ...]]
    """For each function under a decorator of the project, the functions the decorator puts in its place."""
    made_by: Mapping[libcst.CSTNode, tuple[str, ...]] = field(repr=False)
    """The same functions by the decorator that puts them there, where it is written."""
    several: Mapping[libcst.CSTNode, tuple[str, ...]] = field(repr=False)
    """For a call whose object may be of several classes, the methods that it may run, when they are not one family."""
    callers: Mapping[RawFunction, Sequence[Passing]] = field(repr=False)
    """What each function is known to be given, by a call or as a decorator."""
    code: Code = field(repr=False)
    _outgoing: Mapping[str, tuple[CallEdge, ...]] = field(repr=False)

    @classmethod
    def build(cls, symbols: SymbolIndex) -> CallGraph:
        """Find the calls of the project ``symbols`` describes; they are found once and kept with it."""
        if symbols.call_graph is None:
            symbols.call_graph = cls._build(symbols)
        return symbols.call_graph

    @classmethod
    def _build(cls, symbols: SymbolIndex) -> CallGraph:
        builder = _Builder(symbols)
        edges = _in_order(builder.edges)
        return cls(
            edges,
            tuple(sorted(builder.references, key=lambda ref: (ref.module, astuple(ref.span), ref.function, ref.use))),
            _overrides(symbols),
            {name: tuple(sorted(found)) for name, found in sorted(builder.wrappers.items())},
            {node: tuple(sorted(found)) for node, found in builder.made_by.items()},
            builder.several,
            builder.callers,
            builder.code,
            _by_caller(edges),
        )

    def with_calls(
        self,
        proven: Mapping[libcst.Call, str],
        unproven: Mapping[libcst.Call, Sequence[str]],
        alike: Mapping[str, Sequence[str]],
        symbols: SymbolIndex,
    ) -> CallGraph:
        """
        Return the graph with what calls lead to that their own code does not show.

        It takes the place of what was not proven for them. ``alike`` has functions that others may take the place of
        for the same callers, as a method that overrides another one does.
        """
        if not proven and not unproven:
            return self
        sites = {site.node: site for site in self.code.calls}
        targets = [(node, "call", (callee,)) for node, callee in proven.items()]
        targets += [(node, "unproven", callees) for node, callees in unproven.items()]
        edges = [
            edge for edge in self.edges if edge.kind != "unproven" or edge.node not in proven.keys() | unproven.keys()
        ]
        for node, kind, callees in targets:
            site = sites[node]
            span = symbols.span_of(site.module, site.anchor)
            edges += [
                CallEdge(site.caller, callee, site.module, span, kind, node, site.within)
                for callee in callees
                if callee in symbols.functions
            ]
        overrides = {name: tuple(sorted({*self.overrides.get(name, ()), *others})) for name, others in alike.items()}
        merged = dict(sorted((self.overrides | overrides).items()))
        return replace(self, edges=_in_order(edges), overrides=merged, _outgoing=_by_caller(_in_order(edges)))

    def edges_from(self, caller: str) -> tuple[CallEdge, ...]:
        """Return the calls in the body of a function, class or module."""
        return self._outgoing.get(caller, ())


def is_finalizer(node: libcst.BaseExpression) -> bool:
    """Tell whether an expression is ``request.addfinalizer``, by the name of the method."""
    return isinstance(node, libcst.Attribute) and node.attr.value == names.FINALIZER


def _in_order(edges: Iterable[CallEdge]) -> tuple[CallEdge, ...]:
    return tuple(sorted(edges, key=lambda edge: (edge.module, astuple(edge.span), edge.callee, edge.kind)))


def _by_caller(edges: Iterable[CallEdge]) -> dict[str, tuple[CallEdge, ...]]:
    outgoing: dict[str, list[CallEdge]] = {}
    for edge in edges:
        outgoing.setdefault(edge.caller, []).append(edge)
    return {caller: tuple(found) for caller, found in outgoing.items()}


def _overrides(symbols: SymbolIndex) -> dict[str, tuple[str, ...]]:
    """Return, for each method, the methods that run in its place for the objects of some class."""
    found: dict[str, set[str]] = {}
    for cls in symbols.classes:
        first: dict[str, str] = {}
        for current in symbols.order_behind(cls):
            info = symbols.classes.get(current)
            for name in () if info is None else info.scope.bindings:
                method = f"{current}.{name}"
                # An object is made by the constructor of its own class.
                if method not in symbols.functions or name in CONSTRUCTORS:
                    continue
                if first.setdefault(name, method) != method:
                    found.setdefault(method, set()).add(first[name])
    return {method: tuple(sorted(others)) for method, others in sorted(found.items())}


def reference_to(  # noqa: PLR0913, PLR0917
    function: str,
    site: Site[libcst.BaseExpression],
    use: Use,
    call: libcst.Call | None,
    code: Code,
    symbols: SymbolIndex,
) -> ValueReference:
    """Return the reference to a function that is named at a place of ``code.named``."""
    table = code.tables.get(site.node)
    around = None if table is None else code.receivers.get(table)
    if around is not None and symbols.resolve(around.func, site.scope) in names.STARTED_THREADS:
        # ``Thread(target=run, args=(load,))`` gives it on as ``pool.submit(run, load)`` does, and no table has it.
        table, call, use = None, around, "argument"
    given, receiver = site.node, call
    while (
        receiver in code.receivers
        and argument(receiver, 0) is given
        and symbols.resolve(receiver.func, site.scope) in GIVEN_BACK
    ):
        given, receiver = receiver, code.receivers[receiver]
    return ValueReference(
        function=function,
        holder=site.caller,
        module=site.module,
        span=symbols.span_of(site.module, site.node),
        use=use,
        node=site.node,
        call=call,
        receiver=receiver,
        table=table,
        within=site.within,
    )


class _Builder:
    """Finds the edges of a project."""

    def __init__(self, symbols: SymbolIndex) -> None:
        self.symbols = symbols
        self.code = collect_code(symbols)
        self.edges: set[CallEdge] = set()
        self.callers: dict[RawFunction, list[Passing]] = {}
        self.wrappers: dict[str, set[str]] = {}
        self.made_by: dict[libcst.CSTNode, set[str]] = {}
        self.several: dict[libcst.CSTNode, tuple[str, ...]] = {}
        self._classes = SeveralClasses(symbols, self.code)
        self.references: list[ValueReference] = []
        self._reader = CallableReader(symbols, self.code)
        for site in self.code.calls:
            if not site.is_quoted:
                self._add_call(site)
        for site in self.code.reads:
            self._add_read(site)
        for site in self.code.entered:
            self._add_methods(site, symbols.type_of(site.node, site.scope), MANAGERS)
        for site, use, call in self.code.named:
            self._add_reference(site, use, call)
        for site, info in self.code.decorators:
            self._add_decorator(site, info)

    def _add_decorator(self, site: Site[libcst.BaseExpression], info: FunctionInfo) -> None:
        if is_finalizer(site.node):
            self._add(site, info.name, "implicit")  # the test or fixture runs it when it is over
        passing = Passing(site.scope, decorated=info.name)
        for thing in self._reader.read(site.node, site.scope):
            if thing.kind != "function":
                continue
            self._add_caller(thing.name, passing)
            for given in self._reader.returned(thing.name):
                if given.kind == "function" and given.name != info.name:
                    self.wrappers.setdefault(info.name, set()).add(given.name)
                    self.made_by.setdefault(site.node, set()).add(given.name)

    def _add(self, site: Site[libcst.CSTNode], callee: str | None, kind: EdgeKind) -> None:
        if callee is not None and callee in self.symbols.functions:
            span = self.symbols.span_of(site.module, site.anchor)
            self.edges.add(CallEdge(site.caller, callee, site.module, span, kind, site.node, site.within))

    def _add_reference(self, site: Site[libcst.BaseExpression], use: Use, call: libcst.Call | None) -> None:
        if self.code.is_bound(site.node):
            return
        for info in self.symbols.functions_behind(site.node, site.scope):
            if PROPERTIES.isdisjoint(info.decorators):
                self.references.append(reference_to(info.name, site, use, call, self.code, self.symbols))

    def _add_methods(self, site: Site[libcst.CSTNode], cls: str | None, methods: Sequence[str]) -> None:
        if cls is not None and cls in self.symbols.classes:
            for method in methods:
                self._add(site, self.symbols.find_method(cls, method), "implicit")

    def _add_caller(self, callee: str, passing: Passing) -> None:
        for raw in self.symbols.definitions_of(callee, rebound=True):
            self.callers.setdefault(raw, []).append(passing)

    # -- calls -------------------------------------------------------------------------------------------------

    def _add_call(self, site: Site[libcst.Call]) -> None:
        call, scope = site.node, site.scope
        found = resolve_call(
            call, module=site.module, function=site.owner, symbols=self.symbols, manifest=self.symbols.manifest
        )
        if isinstance(found, Resolved):
            callees, kind = [found.target] if found.kind == "project" else [], "call"
        else:
            is_bound = self.code.is_bound(call.func)
            callees, kind = [] if is_bound else list(dict.fromkeys(self._behind(site))), "unproven"
        if several := self._classes.methods(call.func, scope):
            self.several[call] = several
        for callee in dict.fromkeys((*callees, *several)):
            self._add(site, callee, kind if callee in callees else "unproven")
            self._add_caller(callee, Passing(scope, call))
        for cls in (
            () if self.code.is_bound(call.func) else self.symbols.classes_named(without_subscript(call.func), scope)
        ):
            self._add_methods(site, cls, CONSTRUCTORS[1:])
        self._add_passed(site)

    def _behind(self, site: Site[libcst.Call]) -> Iterator[str]:
        """Yield the functions a call may run when the resolver does not prove which."""
        symbols, func, scope = self.symbols, site.node.func, site.scope
        infos = symbols.functions_behind(func, scope) or symbols.functions_behind(*symbols.callee(func, scope))
        yield from (info.name for info in infos)
        if infos:
            return
        made, _ = symbols.classes_read(without_subscript(func), scope)
        for cls in (*symbols.classes_named(without_subscript(func), scope), *made):
            yield symbols.find_method(cls, "__init__") or ""
        if (cls := symbols.type_of(func, scope)) is not None:
            yield symbols.find_method(cls, "__call__") or ""
        if isinstance(func, libcst.Attribute):
            # A method that only the classes deriving from this one have.
            classes, after = symbols.classes_read(func.value, scope)
            if not classes and (holder := symbols.type_of(func.value, scope)) is not None:
                classes = symbols.family(holder)
            yield from (symbols.find_method(cls, func.attr.value, after=after) or "" for cls in classes)
        else:
            yield from self._runs(self._reader.read(func, scope))

    def _add_passed(self, site: Site[libcst.Call]) -> None:
        """Add the function a call passes to a thread, or to ``run_sync``."""
        call = site.node
        callback = run_sync_callback(call, module=site.module, function=site.owner, symbols=self.symbols)
        if callback is not None and isinstance(callback.callback, str):
            self._add(site, callback.callback, "run_sync")
        if self.symbols.resolve(call.func, site.scope) not in names.THREAD_OFFLOADS:
            return
        given = argument(call, 0, "func")
        if given is not None:
            for callee in self._runs(self._reader.read(given, site.scope)):
                self._add(site, callee, "thread")

    def _runs(self, things: Sequence[Thing]) -> Iterator[str]:
        """Yield the functions that a call of any of ``things`` runs."""
        for thing in things:
            if thing.kind == "function":
                yield thing.name
            elif thing.kind in {"class", "instance"}:
                method = "__init__" if thing.kind == "class" else "__call__"
                yield self.symbols.find_method(thing.name, method) or ""

    def _add_read(self, site: Site[libcst.Attribute]) -> None:
        name = self.symbols.resolve(site.node, site.scope)
        info = self.symbols.functions.get(name or "")
        if info is not None and not PROPERTIES.isdisjoint(info.decorators):
            self._add(site, name, "implicit")
