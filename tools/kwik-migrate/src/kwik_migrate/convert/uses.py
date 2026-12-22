"""
The places that may need an ``await`` or an ``async with``, and the factories of sessions they depend on.

Everything here is read from the source once and does not depend on which functions are converted: a ``Use`` says what
is called, from where, and what must hold for it to give a coroutine. ``analysis`` decides.
"""

from __future__ import annotations

from dataclasses import astuple, dataclass, field, replace
from typing import TYPE_CHECKING, Literal

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.decorators import Decorators
from kwik_migrate.convert.families import is_store_session
from kwik_migrate.convert.inference import argument, without_subscript
from kwik_migrate.convert.resolve import (
    CONVERTED_OWNERS,
    OWNERS,
    Resolved,
    resolve_call,
    resolve_on_session,
    run_sync_callback,
)
from kwik_migrate.convert.values import Site as FactorySite
from kwik_migrate.convert.values import State

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence
    from collections.abc import Set as AbstractSet

    from kwik_migrate.convert.calls import CallGraph
    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.convert.symbols import FunctionInfo, SymbolIndex
    from kwik_migrate.convert.values import Value

Form = Literal["await", "enter"]
Target = Literal["kwik", "project", "session", "loop", "consumer", "maker"]
Place = Literal["body", "lambda", "generator", "annotation", "run_sync"]
"""
The innermost code around a call: the ``body`` of its function, where a comprehension counts as well, or something in it
that cannot await. ``run_sync`` is a lambda that ``run_sync`` calls with a sync session.
"""

ENTERED_TYPES = (names.SESSION, names.CONNECTION, names.ASYNC_SESSION, names.ASYNC_CONNECTION)
"""The classes whose objects ``with`` enters."""
SYNC_SESSION_CONTEXTS = frozenset(name for name, cls in names.SESSION_CONTEXTS.items() if cls == names.SESSION)


@dataclass(frozen=True, order=True)
class CallSite:
    """The place of a call, or of another expression, in the original source: lines from 1, columns from 0."""

    module: str
    line: int
    column: int
    end_line: int
    end_column: int


@dataclass(frozen=True, eq=False)
class Use:
    """
    A call, or an object that ``with`` enters, that is async on conditions.

    A call of a function of the ``project`` gives a coroutine when that function is converted, one of a coroutine of
    ``kwik`` always. One of a ``session`` does when its session is async: each factory in ``needs`` is then rewritten.
    ``passes`` has the factories of the sessions that are given to a coroutine. A ``loop`` is a call of ``asyncio.run``,
    which fails where an event loop runs already, and has to be an ``await`` there. A ``consumer`` needs a sync engine,
    connection or session: the use fails when the one it is given is async. So does a ``maker``, which makes a sync
    session, or a factory of them, of whatever it is given.
    """

    site: CallSite
    code: Site[libcst.BaseExpression] = field(repr=False)
    form: Form
    kind: Target
    target: str
    place: Place
    within: CallSite | None = None
    """The expression that cannot await, for any place but the body and an annotation."""
    consumer: str | None = None
    """What reads a generator expression to its end, for that place."""
    needs: frozenset[CallSite] = frozenset()
    passes: frozenset[CallSite] = frozenset()
    is_done: bool = False
    """The call is awaited already, or entered with ``async with``."""
    is_untold: bool = False
    """The object may be a session or another one, so it is not proven that its method is a coroutine."""
    is_mixed: bool = False
    """One source of the object is certainly sync, and others become async. It may also be passed to ``target``."""
    runner: str | None = None
    """The function that is given the coroutine and runs it."""

    @property
    def holder(self) -> str:
        """The function, class or module whose code it is in."""
        return self.code.caller


@dataclass(frozen=True, eq=False)
class Factory:
    """A call of a factory of kwik; ``needs`` are the ones it depends on in turn."""

    site: CallSite
    code: Site[libcst.BaseExpression] = field(repr=False)
    name: str
    needs: frozenset[CallSite]


@dataclass(frozen=True, eq=False)
class Uses:
    """The uses of a project, module by module, and what its calls pass."""

    uses: tuple[Use, ...]
    factories: Mapping[CallSite, Factory]
    sync_calls: frozenset[libcst.CSTNode]
    """The calls that pass a sync session, or are made on an object that has one."""
    in_run_sync: frozenset[libcst.CSTNode]
    """The calls in a lambda that ``run_sync`` runs."""
    passes: Mapping[libcst.CSTNode, frozenset[CallSite]]
    """The factories of the sessions a call of a function of the project passes, or is made on, when there are any."""
    decorators: Decorators
    run_by: Mapping[libcst.CSTNode, str]
    """What runs the coroutine of a call it is given, by the call."""
    symbols: SymbolIndex = field(repr=False)

    def sites_of(self, value: Value) -> frozenset[CallSite]:
        """Return the factories a value comes from."""
        return factories_of(value, self.symbols)


def find_uses(
    symbols: SymbolIndex,
    graph: CallGraph,
    store_attributes: Mapping[str, frozenset[str]],
    more: Mapping[libcst.Call, str],
    excluded: AbstractSet[str],
) -> Uses:
    """
    Find the uses of a project.

    ``store_attributes`` are those that hold the session of a store. ``more`` has calls that lead to a function of the
    project, or to a coroutine of kwik, although their own code does not prove it. The functions in ``excluded`` work on
    a sync connection.
    """
    finder = _Finder(symbols, graph, store_attributes, more, excluded)
    finder.read()
    uses = tuple(sorted(finder.uses, key=lambda use: (use.site, use.form, use.target)))
    return Uses(
        uses,
        finder.factories,
        frozenset(finder.sync_calls),
        frozenset(finder.in_run_sync),
        finder.passes,
        finder.decorators,
        finder.runners,
        symbols,
    )


class _Finder:
    def __init__(
        self,
        symbols: SymbolIndex,
        graph: CallGraph,
        store_attributes: Mapping[str, frozenset[str]],
        more: Mapping[libcst.Call, str],
        excluded: AbstractSet[str],
    ) -> None:
        self.uses: list[Use] = []
        self.factories: dict[CallSite, Factory] = {}
        self.sync_calls: set[libcst.CSTNode] = set()
        self.in_run_sync: set[libcst.CSTNode] = set()
        self.passes: dict[libcst.CSTNode, frozenset[CallSite]] = {}
        self.runners: dict[libcst.CSTNode, str] = {}
        self.decorators = Decorators(symbols, graph.code)
        self._symbols = symbols
        self._graph = graph
        self._code = graph.code
        self._store_attributes = store_attributes
        self._more = more
        self._excluded = excluded
        self._calls = {site.node: site for site in graph.code.calls if not site.is_quoted}
        self._entered = {site.node for site in graph.code.entered}
        self._readers: dict[libcst.CSTNode, str] = {}
        self._callbacks: set[libcst.CSTNode] = set()
        self._known: frozenset[CallSite] = frozenset()
        self._factory_calls: dict[CallSite, FactorySite] = {}

    def read(self) -> None:
        """Fill the tables."""
        for site in self._calls.values():
            self._read_consumer(site)
        for node, site in self._calls.items():
            if any(inner in self._callbacks for inner in site.within):
                self.in_run_sync.add(node)
            self._read_call(site)
        for site in self._code.entered:
            self._read_entered(site)
        callees: dict[libcst.CSTNode, list[str]] = {}
        for edge in self._graph.edges:
            if edge.kind in {"call", "unproven", "thread"}:
                callees.setdefault(edge.node, []).append(edge.callee)
        for node, site in self._calls.items():
            if node in callees:
                self._read_passed(site, callees[node])
        for own, need in self._factory_calls.items():
            # Its own code does not show that it makes a session: only a caller that passes it one does.
            self.factories.setdefault(own, Factory(own, self._calls[need.call], need.factory, frozenset()))

    def _at(self, site: Site[libcst.CSTNode], node: libcst.CSTNode | None = None) -> CallSite:
        span = self._symbols.span_of(site.module, node or site.node)
        return CallSite(site.module, *astuple(span))

    # -- around a call -----------------------------------------------------------------------------------------

    def _read_consumer(self, site: Site[libcst.Call]) -> None:
        """Note what a call does with the coroutines, generator expressions and lambdas it is given."""
        call = site.node
        name = self._symbols.resolve(call.func, site.scope) or ""
        method = call.func.attr.value if isinstance(call.func, libcst.Attribute) else ""
        if name in names.COROUTINE_CONSUMERS or method in names.COROUTINE_CONSUMER_METHODS:
            for arg in call.args:
                for node in _coroutines(arg.value):
                    self.runners[node] = name or method
        is_join = method == "join" and isinstance(call.func, libcst.Attribute)
        if name in names.GENERATOR_CONSUMERS or is_join:
            for arg in call.args:
                if isinstance(arg.value, libcst.GeneratorExp):
                    self._readers[arg.value] = "str.join" if is_join else name.removeprefix("builtins.")
        callback = run_sync_callback(call, module=site.module, function=site.owner, symbols=self._symbols)
        if callback is not None and isinstance(callback.callback, libcst.Lambda):
            self._callbacks.add(callback.callback)

    def _add(  # noqa: PLR0913
        self,
        site: Site[libcst.BaseExpression],
        form: Form,
        kind: Target,
        target: str,
        *,
        needs: frozenset[CallSite] = frozenset(),
        passes: frozenset[CallSite] = frozenset(),
        is_untold: bool = False,
        is_mixed: bool = False,
    ) -> None:
        place: Place = "annotation" if site.node in self._code.in_annotations else "body"
        within = None
        for node in site.within:
            if isinstance(node, libcst.Lambda):
                place, within = "run_sync" if node in self._callbacks else "lambda", node
            elif isinstance(node, libcst.GeneratorExp):
                place, within = "generator", node
        self.uses.append(
            Use(
                self._at(site),
                site,
                form,
                kind,
                target,
                place,
                within=None if within is None else self._at(site, within),
                consumer=self._readers.get(within) if within is not None else None,
                needs=needs,
                passes=passes,
                is_done=site.node in self._code.awaited,
                is_untold=is_untold,
                is_mixed=is_mixed,
                runner=self.runners.get(site.node),
            )
        )

    # -- calls -------------------------------------------------------------------------------------------------

    def _resolved(self, site: Site[libcst.Call]) -> Resolved | None:
        symbols, call = self._symbols, site.node
        if (target := self._more.get(call)) is not None:
            return Resolved(target, "project" if target in symbols.functions else "kwik")
        found = resolve_call(call, module=site.module, function=site.owner, symbols=symbols, manifest=symbols.manifest)
        if isinstance(found, Resolved):
            return found
        if isinstance(call.func, libcst.Attribute) and is_store_session(
            call.func.value, site.scope, symbols, self._store_attributes
        ):
            return resolve_on_session(call, scope=site.scope, symbols=symbols)
        return None

    def _read_call(self, site: Site[libcst.Call]) -> None:
        call, scope = site.node, site.scope
        self._read_factory(site)
        if self._symbols.resolve(call.func, scope) == names.ASYNCIO_RUN:
            self._add(site, "await", "loop", names.ASYNCIO_RUN)
        self._read_sync_object(site)
        found = self._resolved(site)
        if found is None:
            if (callee := self._decorated(site)) is not None:
                self._add(site, "await", "project", callee.name, passes=self._passed(call, scope))
            else:
                self._read_untold(site)
                self._read_mixed(site)
            return
        if found.kind == "project":
            self._add(site, "await", "project", found.target, passes=self._passed(call, scope))
        elif found.kind == "kwik":
            if call in self._more or self._symbols.manifest.is_coroutine(found.target):
                self._add_mixed(site, call, found.target)
                self._add(site, "await", "kwik", found.target, passes=self._passed(call, scope))
        elif found.owner is not None and isinstance(call.func, libcst.Attribute):
            known = self._symbols.manifest.session_methods.get((found.owner, found.target))
            target = f"{found.owner}.{found.target}"
            needs = (
                self._sites(self._symbols.origins.value(call.func.value, scope)) if found.conditions else frozenset()
            )
            if known is not None and known.context_manager and call in self._entered:
                self._add(site, "enter", "session", target, needs=needs)
            elif found.kind == "session_awaitable":
                self._add(site, "await", "session", target, needs=needs)

    def _read_sync_object(self, site: Site[libcst.Call]) -> None:
        """Add a call of a library that needs a sync engine, connection or session and is given another one."""
        func, origins = site.node.func, self._symbols.origins
        name = self._symbols.resolve(func, site.scope) or ""
        method = func.attr.value if isinstance(func, libcst.Attribute) else ""
        kind: Target = "consumer"
        given = [arg.value for arg in site.node.args]
        cls = self._symbols.resolve(without_subscript(func), site.scope) or ""
        if any(self._symbols.is_subclass(cls, maker) for maker in names.SYNC_MAKERS):
            kind, method = "maker", cls.rpartition(".")[2]
        elif name not in names.SYNC_OBJECT_FUNCTIONS and method not in names.SYNC_OBJECT_METHODS:
            given = [
                arg.value for arg in site.node.args if arg.keyword and arg.keyword.value == names.SYNC_OBJECT_KEYWORD
            ]
        found = [value for node in given if (value := origins.value(node, site.scope)).state == State.ASYNC]
        if found:
            needs = frozenset().union(*(self._sites(value) for value in found))
            self._add(site, "await", kind, method or name.rpartition(".")[2], needs=needs)

    def _decorated(self, site: Site[libcst.Call]) -> FunctionInfo | None:
        """Return the function a call leads to when only its decorators, which give its coroutine, hide it."""
        symbols, func = self._symbols, site.node.func
        found = symbols.functions_behind(func, site.scope)
        if len(found) != 1 or self._code.is_bound(func) or symbols.variable_bindings(found[0].name):
            return None
        [info] = found
        is_stub = info.class_name is not None and symbols.is_protocol(info.class_name)
        is_known = symbols.functions[info.name] is info and info.name not in symbols.redefinitions
        return info if is_known and not is_stub and info.decorators and self.decorators.give_coroutine(info) else None

    def _read_untold(self, site: Site[libcst.Call]) -> None:
        """Add a method that is a coroutine of one of the classes its object may be of."""
        func = site.node.func
        if not isinstance(func, libcst.Attribute) or self._symbols.type_of(func.value, site.scope) is not None:
            return
        methods = [self._symbols.manifest.session_methods.get((owner, func.attr.value)) for owner in OWNERS.values()]
        if not any(method is not None and method.awaitable for method in methods):
            return
        value = self._symbols.origins.value(func.value, site.scope)
        if value.state == State.ASYNC and value.kind not in CONVERTED_OWNERS:
            self._add(site, "await", "session", func.attr.value, needs=self._sites(value), is_untold=True)

    def _read_mixed(self, site: Site[libcst.Call]) -> None:
        """Add a method that is a coroutine of an object which is a sync one or an async one."""
        func = site.node.func
        if not isinstance(func, libcst.Attribute):
            return
        value = self._symbols.origins.value(func.value, site.scope)
        method = self._symbols.manifest.session_methods.get(
            (CONVERTED_OWNERS.get(value.kind or "", ""), func.attr.value)
        )
        if is_mixed(value) and method is not None and (method.awaitable or site.node in self._entered):
            self._add(site, "await", "session", func.attr.value, needs=self._sites(value), is_mixed=True)

    def _add_mixed(self, site: Site[libcst.Call], call: libcst.Call, target: str) -> None:
        """Add the objects of either kind, or that hold one, that a call passes to a function."""
        for node in given_to(call):
            for value in _inside(self._symbols.origins.value(node, site.scope)):
                if is_mixed(value):
                    given = replace(site, node=node, anchor=node)
                    self._add(given, "await", "session", target, needs=self._sites(value), is_mixed=True)
                    break

    def _read_entered(self, site: Site[libcst.BaseExpression]) -> None:
        """Add what ``with`` enters besides the methods of sessions, engines and connections."""
        node, scope = site.node, site.scope
        if not isinstance(node, libcst.Call) or not isinstance(node.func, libcst.Attribute):
            value = self._symbols.origins.entered(node, scope)
            if is_mixed(value):
                target = (value.kind or "").rpartition(".")[2]
                self._add(site, "enter", "session", target, needs=self._sites(value), is_mixed=True)
                return
        callee = self._symbols.resolve(node.func, scope) if isinstance(node, libcst.Call) else None
        type_ = self._symbols.type_of(node, scope)
        is_scope = callee in SYNC_SESSION_CONTEXTS
        if is_scope and node in self._code.awaited:
            return  # one that has the same name in 2.0
        if type_ is None and not is_scope and not self._gives_generator(site):
            type_ = self._symbols.origins.value(node, scope).kind
        if not is_scope and (type_ is None or not self._is_entered(type_)):
            return
        if isinstance(node, libcst.Call):
            found = self._resolved(self._calls[node])
            if found is not None and found.kind.startswith("session"):
                return
        value = self._symbols.origins.entered(node, scope)
        if value.state != State.ASYNC:
            return
        target = callee if is_scope and callee is not None else (type_ or "").rpartition(".")[2]
        self._add(site, "enter", "session", target, needs=self._sites(value))
        if is_scope and callee is not None:
            self._add_factory(self._calls[node], callee, value)

    def _gives_generator(self, site: Site[libcst.BaseExpression]) -> bool:
        """Tell whether ``with`` enters a context manager made of a generator, and not what it yields."""
        func = site.node.func if isinstance(site.node, libcst.Call) else None
        return func is not None and any(info.is_generator for info in self._symbols.functions_behind(func, site.scope))

    def _is_entered(self, type_: str) -> bool:
        return any(self._symbols.is_subclass(type_, cls) for cls in ENTERED_TYPES)

    # -- sessions ----------------------------------------------------------------------------------------------

    def _sites(self, value: Value) -> frozenset[CallSite]:
        found = factories_of(value, self._symbols)
        if not found <= self._known:
            for need in value.conditions:
                if isinstance(need, FactorySite):
                    self._factory_calls[self._at(self._calls[need.call])] = need
            self._known |= found
        return found

    def _read_passed(self, site: Site[libcst.Call], callees: Sequence[str]) -> None:
        """Note what a call passes to a function of the project, with the object whose method it calls."""
        found: set[CallSite] = set()
        call = call_in_thread(site.node, site.scope, self._symbols) or site.node
        for node in given_to(call):
            found |= self._sites(self._symbols.origins.value(node, site.scope))
            if self._symbols.origins.holds_sync(node, site.scope):
                self.sync_calls.add(site.node)
        if found:
            self.passes[site.node] = frozenset(found)
        for callee in callees:
            self._add_mixed(site, call, callee)
        if (sync := next((callee for callee in callees if callee in self._excluded), None)) is not None:
            values = [self._symbols.origins.value(arg.value, site.scope) for arg in call.args]
            given = [value for value in values if value.state == State.ASYNC]
            if given:
                needs = frozenset().union(*map(self._sites, given))
                self._add(site, "await", "consumer", sync, needs=needs)

    def _passed(self, call: libcst.Call, scope: Scope) -> frozenset[CallSite]:
        """Return the factories of the sessions that a call of a coroutine passes."""
        return frozenset().union(*(self._sites(self._symbols.origins.value(node, scope)) for node in given_to(call)))

    def _read_factory(self, site: Site[libcst.Call]) -> None:
        call, symbols = site.node, self._symbols
        name = symbols.resolve(without_subscript(call.func), site.scope) or ""
        if name not in names.FACTORY_RESULTS:
            if symbols.type_of(call.func, site.scope) != names.SESSIONMAKER:
                return
            name = names.SESSIONMAKER
        value = symbols.origins.value(call, site.scope)
        if any(isinstance(need, FactorySite) and need.call is call for need in value.conditions):
            self._add_factory(site, name, value)

    def _add_factory(self, site: Site[libcst.Call], name: str, value: Value) -> None:
        own = self._at(site)
        self.factories[own] = Factory(own, site, name, self._sites(value) - {own})


def factories_of(value: Value, symbols: SymbolIndex) -> frozenset[CallSite]:
    """Return the places of the factories of kwik that a value comes from."""
    needs = [need for need in value.conditions if isinstance(need, FactorySite)]
    return frozenset(
        CallSite(need.scope.module, *astuple(symbols.span_of(need.scope.module, need.call))) for need in needs
    )


def is_mixed(value: Value) -> bool:
    """Tell whether a value is a session, engine or connection that certain sources make sync and others may not."""
    return value.state == State.DOUBT and value.kind in CONVERTED_OWNERS


def _inside(value: Value) -> Iterable[Value]:
    """Yield a value and those that its object was made from."""
    yield value
    for _, inner in value.given or ():
        yield from _inside(inner)


def given_to(call: libcst.Call) -> list[libcst.BaseExpression]:
    """Return the arguments of a call, and the object when it calls a method."""
    receiver = [call.func.value] if isinstance(call.func, libcst.Attribute) else []
    return [*(arg.value for arg in call.args), *receiver]


def _coroutines(node: libcst.BaseExpression) -> Iterable[libcst.BaseExpression]:
    """Yield the expressions that give the coroutines in an argument, one or many."""
    match node:
        case libcst.ListComp(elt=elt) | libcst.SetComp(elt=elt) | libcst.GeneratorExp(elt=elt):
            yield from _coroutines(elt)
        case libcst.List(elements=elements) | libcst.Tuple(elements=elements) | libcst.Set(elements=elements):
            for element in elements:
                yield from _coroutines(element.value)
        case libcst.IfExp(body=left, orelse=right):
            yield from _coroutines(left)
            yield from _coroutines(right)
        case _:
            yield node


def call_in_thread(call: libcst.Call, scope: Scope, symbols: SymbolIndex) -> libcst.Call | None:
    """
    Return the call that a thread makes, None when ``call`` starts none or does not show what the thread runs.

    It has the arguments of ``partial``, when the function is in one, before those of ``call``.
    """
    given = argument(call, 0, "func") if symbols.resolve(call.func, scope) in names.THREAD_OFFLOADS else None
    if given is None:
        return None
    args = [arg for arg in call.args if arg.value is not given]
    if isinstance(given, libcst.Call) and symbols.resolve(given.func, scope) == names.PARTIAL:
        function = argument(given, 0)
        if function is None:
            return None
        return libcst.Call(function, [*(arg for arg in given.args if arg.value is not function), *args])
    return libcst.Call(given, args)


def direct_offload(call: libcst.Call, scope: Scope, symbols: SymbolIndex) -> str | None:
    """
    Return the function that ``call`` runs in a thread when its name is written there, also inside ``partial``.

    Only then can the call be replaced by one of the function.
    """
    started = call_in_thread(call, scope, symbols)
    if started is None or not isinstance(started.func, libcst.Name | libcst.Attribute):
        return None
    name = symbols.resolve(started.func, scope)
    return name if name in symbols.functions and not symbols.variable_bindings(name) else None
