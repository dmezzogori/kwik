"""
The places that may need an ``await`` or an ``async with``, and the factories of sessions they depend on.

Everything here is read from the source once and does not depend on which functions are converted: a ``Use`` says what
is called, from where, and what must hold for it to give a coroutine. ``analysis`` decides.

A call also says what it passes: a session that is sync for certain, one that is async, both, or one that the callers
of the function around it give. What calls a function that is passed on, as in ``pool.submit(load, session)``, is read
as such a call.
"""

from __future__ import annotations

from dataclasses import astuple, dataclass, field, replace
from typing import TYPE_CHECKING, Literal

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.calls import CallEdge
from kwik_migrate.convert.decorators import Decorators
from kwik_migrate.convert.families import is_store_session
from kwik_migrate.convert.inference import argument, without_subscript
from kwik_migrate.convert.resolve import (
    CONVERTED_OWNERS,
    OWNERS,
    Resolved,
    method_of,
    resolve_call,
    resolve_on_session,
    run_sync_callback,
)
from kwik_migrate.convert.scopes import LOCALS, Assigned, Derived, Entered, Received, bound_names
from kwik_migrate.convert.sites import Site
from kwik_migrate.convert.values import Handed as GivenByCallers
from kwik_migrate.convert.values import Site as FactorySite
from kwik_migrate.convert.values import State

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping, Sequence
    from collections.abc import Set as AbstractSet

    from kwik_migrate.convert.calls import CallGraph, ValueReference
    from kwik_migrate.convert.scopes import Binding, Scope
    from kwik_migrate.convert.sites import Code
    from kwik_migrate.convert.symbols import FunctionInfo, SymbolIndex
    from kwik_migrate.convert.values import Value

Form = Literal["await", "enter"]
Target = Literal["kwik", "project", "session", "loop", "consumer", "maker", "started"]
Place = Literal["body", "lambda", "generator", "annotation", "run_sync"]
"""
The innermost code around a call: the ``body`` of its function, where a comprehension counts as well, or something in it
that cannot await. ``run_sync`` is a lambda that ``run_sync`` calls with a sync session.
"""

ENTERED_TYPES = (names.SESSION, names.CONNECTION, names.ASYNC_SESSION, names.ASYNC_CONNECTION)
"""The classes whose objects ``with`` enters."""
KINDS_OF_PARTS: dict[State, Literal["sync", "async", "either"]] = {
    State.SYNC: "sync",
    State.ASYNC: "async",
    State.DOUBT: "either",
}
AWAITED_LATER = "await"
"""Stands for what runs a coroutine that a variable holds, when that is an ``await`` of the variable."""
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
    session, or a factory of them, of whatever it is given. What is ``started`` is a connection that ``with`` enters
    and that ``async with`` cannot, since it is started already when it is async.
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
    takes: frozenset[str] = frozenset()
    """The functions around the code whose callers give the session, when no factory is known to make it."""
    passes: frozenset[CallSite] = frozenset()
    is_done: bool = False
    """The call is awaited already, or entered with ``async with``."""
    is_untold: bool = False
    """The object may be a session or another one, so it is not proven that its method is a coroutine."""
    is_mixed: bool = False
    """One source of the object is certainly sync, and others become async. It may also be passed to ``target``."""
    runner: str | None = None
    """The function that is given the coroutine and runs it, or ``AWAITED_LATER``."""
    fix: str | None = None
    """What to write instead, when it is made of the code itself."""

    @property
    def holder(self) -> str:
        """The function, class or module whose code it is in."""
        return self.code.caller

    @property
    def is_of_session(self) -> bool:
        """Tell whether it is a method or a ``with`` of a session, an engine, a connection or a transaction."""
        return self.kind in {"session", "started"}


@dataclass(frozen=True, eq=False)
class Factory:
    """A call of a factory of kwik; ``needs`` are the ones it depends on in turn."""

    site: CallSite
    code: Site[libcst.BaseExpression] = field(repr=False)
    name: str
    needs: frozenset[CallSite]


@dataclass(frozen=True)
class Part:
    """
    A session, engine or connection that a call passes, or that an object it passes has.

    ``text`` is what gives it in the source, ``made`` the code that makes it, when that is in sight, and ``place`` the
    function or module with that code. It is of ``either`` kind when it has sources of both.
    """

    text: str
    kind: Literal["sync", "async", "either"]
    needs: frozenset[CallSite] = frozenset()
    made: str = ""
    place: str = ""


@dataclass(frozen=True, eq=False)
class Handed:
    """
    A call that something else makes of a function it is given, as in ``pool.submit(load, session)``.

    ``edge`` is that call: its ``node`` is made of the arguments in the source, and its place is that of the function.
    """

    reference: ValueReference
    edge: CallEdge
    site: Site[libcst.Call]


@dataclass(frozen=True, eq=False)
class Uses:
    """The uses of a project, module by module, and what its calls pass."""

    uses: tuple[Use, ...]
    factories: Mapping[CallSite, Factory]
    sync_calls: frozenset[libcst.CSTNode]
    """The calls that pass a sync session, or are made on an object that has one."""
    both: Mapping[libcst.CSTNode, tuple[Part, ...]]
    """Those of them that pass an async one too, or an object that has one, with all that they pass."""
    taken: Mapping[libcst.CSTNode, frozenset[str]]
    """The calls that pass a session which the callers of a function around them give, with these functions."""
    in_run_sync: frozenset[libcst.CSTNode]
    """The calls in a lambda that ``run_sync`` runs."""
    passes: Mapping[libcst.CSTNode, frozenset[CallSite]]
    """The factories of the sessions a call of a function of the project passes, or is made on, when there are any."""
    handed: tuple[Handed, ...]
    """The calls that are made elsewhere of the functions that are passed on, when their arguments are known."""
    decorators: Decorators
    run_by: Mapping[libcst.CSTNode, str]
    """What runs the coroutine of a call it is given, by the call; a variable may hold it in between."""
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
        finder.both,
        finder.taken,
        frozenset(finder.in_run_sync),
        finder.passes,
        tuple(finder.handed),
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
        self.both: dict[libcst.CSTNode, tuple[Part, ...]] = {}
        self.taken: dict[libcst.CSTNode, frozenset[str]] = {}
        self.in_run_sync: set[libcst.CSTNode] = set()
        self.passes: dict[libcst.CSTNode, frozenset[CallSite]] = {}
        self.runners: dict[libcst.CSTNode, str] = {}
        self.handed: list[Handed] = []
        self.decorators = Decorators(symbols, graph.code)
        self._symbols = symbols
        self._graph = graph
        self._code = graph.code
        self._store_attributes = store_attributes
        self._more = more
        self._excluded = excluded
        self._calls = {site.node: site for site in graph.code.calls if not site.is_quoted}
        self._entered = {site.node for site in graph.code.entered}
        self._opened = {connect for node in self._entered if (connect := connection_with_options(node)) is not None}
        """The calls of ``connect`` whose connection gets options before ``with`` enters it."""
        self._readers: dict[libcst.CSTNode, str] = {}
        self._given: dict[libcst.Name, tuple[Scope, str, bool]] = {}
        """The variables that are awaited, or given to what runs a coroutine or many, with where and with what does."""
        self._callbacks: set[libcst.CSTNode] = set()
        self._known: frozenset[CallSite] = frozenset()
        self._factory_calls: dict[CallSite, FactorySite] = {}

    def read(self) -> None:
        """Fill the tables."""
        for site in self._calls.values():
            self._read_consumer(site)
        self._given |= {node: (scope, AWAITED_LATER, False) for node, scope in self._code.awaited_names}
        self._read_held()
        self.in_run_sync = {node for node, site in self._calls.items() if not self._callbacks.isdisjoint(site.within)}
        for site in self._calls.values():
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
        self._read_handed()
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
                is_many = arg.star == "*" or name in names.CONSUMERS_OF_MANY
                for node in _coroutines(arg.value, is_many=arg.star == "*"):
                    self.runners[node] = name or method
                    if isinstance(node, libcst.Name):
                        self._given[node] = (site.scope, name or method, is_many)
        is_join = method == "join" and isinstance(call.func, libcst.Attribute)
        if name in names.GENERATOR_CONSUMERS or is_join:
            for arg in call.args:
                if isinstance(arg.value, libcst.GeneratorExp):
                    self._readers[arg.value] = "str.join" if is_join else name.removeprefix("builtins.")
        callback = run_sync_callback(call, module=site.module, function=site.owner, symbols=self._symbols)
        if callback is not None and isinstance(callback.callback, libcst.Lambda):
            self._callbacks.add(callback.callback)

    def _read_held(self) -> None:
        """
        Note the coroutines that a variable holds until something awaits or runs it.

        A name with several values holds them when it is used for nothing else: another value may be a result.
        """
        pending = list(self._given.items())
        while pending:
            node, (scope, runner, is_many) = pending.pop()
            binder, bindings = self._symbols.possible_bindings(node.value, scope)
            raw = None if binder is None else self._symbols.raw_functions.get(binder)
            if binder is None or raw is None:
                continue
            if len(bindings) > 1 and not _loads(raw.node.body, node.value) <= self._given.keys():
                continue
            values = [(b.value, is_many) for b in bindings if isinstance(b, Assigned) and b.value is not None]
            values += [(b.source, True) for b in bindings if isinstance(b, Derived)]
            values += [(b.source, False) for b in binder.added.get(node.value, ())]
            for value, holds_many in values:
                for one in _coroutines(value, is_many=holds_many):
                    if isinstance(one, libcst.Name) and one not in self._given:
                        self._given[one] = (scope, runner, holds_many)
                        pending.append((one, self._given[one]))
                    self.runners.setdefault(one, runner)

    def _add(  # noqa: PLR0913
        self,
        site: Site[libcst.BaseExpression],
        form: Form,
        kind: Target,
        target: str,
        *,
        values: Iterable[Value] = (),
        passes: frozenset[CallSite] = frozenset(),
        is_untold: bool = False,
        is_mixed: bool = False,
        fix: str | None = None,
    ) -> None:
        """Add a use of what ``target`` names; ``values`` are the sessions it depends on."""
        values = list(values)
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
                needs=frozenset().union(*map(self._sites, values)),
                takes=frozenset().union(*(self._taken(value, site) for value in values)),
                passes=passes,
                is_done=site.node in self._code.awaited,
                is_untold=is_untold,
                is_mixed=is_mixed,
                runner=self.runners.get(site.node),
                fix=fix,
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
            self._read_session_method(site, found.owner, found.target)

    def _read_session_method(self, site: Site[libcst.Call], owner: str, method: str) -> None:
        """Add the call of a method of a session, engine, connection or transaction that is async."""
        call = site.node
        if call in self._opened:
            return  # ``async with`` opens it, and enters what gives it the options
        known = method_of(owner, method, self._symbols.manifest)
        if known is None or not isinstance(call.func, libcst.Attribute):
            return
        target, values = f"{owner}.{method}", [self._symbols.origins.value(call.func.value, site.scope)]
        is_manager = known.context_manager or connection_with_options(call) is not None
        if is_manager and call in self._entered:
            self._add(site, "enter", "session", target, values=values)
        elif self._gives_started(call, owner, method):
            self._add_started(site, target, values)
        elif known.awaitable or (known.context_manager and self._is_kept(site)):
            self._add(site, "await", "session", target, values=values)

    def _is_kept(self, site: Site[libcst.Call]) -> bool:
        """
        Tell whether a transaction is begun and dropped, or kept in a variable that ``with`` does not enter.

        An async one begins when it is awaited or entered.
        """
        if site.node in self._code.statements:
            return True
        entered = {
            item.node.value
            for item in self._code.entered
            if isinstance(item.node, libcst.Name) and item.scope is site.scope
        }
        return any(
            isinstance(binding, Assigned) and binding.value is site.node and name not in entered
            for name, bindings in site.scope.bindings.items()
            for binding in bindings
        )

    # -- started connections -----------------------------------------------------------------------------------

    def _gives_started(self, call: libcst.Call, owner: str, method: str) -> bool:
        """Tell whether ``with`` enters what a coroutine gives, which is a connection that is started already."""
        is_plain = call in self._entered and call not in self._code.awaited
        return is_plain and (owner, method) in names.STARTED_CONNECTIONS

    def _add_started(self, site: Site[libcst.BaseExpression], target: str, values: Iterable[Value]) -> None:
        """Add a connection that is started already by the time that ``with`` enters it."""
        name = next((alias for item, alias in self._code.aliases if item is site.node), None)
        self._add(site, "enter", "started", target, values=values, fix=_unentered(site.node, name))

    def _is_started(self, node: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether a connection comes from a coroutine, also through a variable, and not from the engine."""
        match node:
            case libcst.Await(
                expression=libcst.Call(func=libcst.Attribute(value=holder, attr=libcst.Name(value=method)))
            ):
                owner = CONVERTED_OWNERS.get(self._symbols.origins.value(holder, scope).kind or "")
                return (owner, method) in names.STARTED_CONNECTIONS
            case libcst.Name(value=name):
                _, bindings = self._symbols.possible_bindings(name, scope)
                made = [(b.value, b.scope) for b in bindings if isinstance(b, Assigned) and b.value is not None]
                # A call that is not awaited yet will be.
                return any(
                    self._is_started(libcst.Await(value) if isinstance(value, libcst.Call) else value, at)
                    for value, at in made
                    if not isinstance(value, libcst.Name)
                )
        return False

    # -- sync objects ------------------------------------------------------------------------------------------

    def _read_sync_object(self, site: Site[libcst.Call]) -> None:
        """Add a call of a library that needs a sync engine, connection or session and is given another one."""
        func = site.node.func
        name = self._symbols.resolve(func, site.scope) or ""
        method = func.attr.value if isinstance(func, libcst.Attribute) else ""
        kind: Target = "consumer"
        given = [arg.value for arg in site.node.args]
        cls = self._symbols.resolve(without_subscript(func), site.scope) or ""
        if any(self._symbols.is_subclass(cls, maker) for maker in names.SYNC_MAKERS):
            kind, method = "maker", cls.rpartition(".")[2]
        elif (
            isinstance(func, libcst.Attribute) and method == names.CONFIGURE and name not in names.SYNC_OBJECT_FUNCTIONS
        ):
            kind, given = "maker", given if self._makes_sync_sessions(func.value, site.scope) else []
        elif name not in names.SYNC_OBJECT_FUNCTIONS and method not in names.SYNC_OBJECT_METHODS:
            given = [
                arg.value for arg in site.node.args if arg.keyword and arg.keyword.value == names.SYNC_OBJECT_KEYWORD
            ]
        self._add_consumer(site, kind, method or name.rpartition(".")[2], given)

    def _makes_sync_sessions(self, node: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether an object is a session factory of SQLAlchemy that stays one."""
        value = self._symbols.origins.value(node, scope)
        return value.state == State.SYNC and value.kind == names.SESSIONMAKER

    def _add_consumer(
        self, site: Site[libcst.Call], kind: Target, target: str, given: Iterable[libcst.BaseExpression]
    ) -> None:
        """Add a call that needs a sync object, when one of those it is ``given`` is async, or becomes it."""
        values = {node: self._symbols.origins.value(node, site.scope) for node in given}
        found = [node for node, value in values.items() if value.state == State.ASYNC]
        # What is an async one today fails today, in code that is async already.
        is_new = not getattr(site.owner, "is_async", False) or not all(
            self._is_async_today(n, site.scope) for n in found
        )
        if found and is_new:
            self._add(site, "await", kind, target, values=[values[node] for node in found])

    def _is_async_today(self, node: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether the source annotates an object as one of an async class, or makes it by one."""
        symbols = self._symbols
        bindings: Iterable[Binding] = ()
        match node:
            case libcst.Await(expression=inner) | libcst.NamedExpr(value=inner):
                return self._is_async_today(inner, scope)
            case libcst.Call(func=func):
                if (symbols.resolve(without_subscript(func), scope) or "") in names.ASYNC_MAKERS:
                    return True
                return isinstance(func, libcst.Attribute) and self._is_async_today(func.value, scope)
            case libcst.Name():
                _, bindings = symbols.possible_bindings(node.value, scope)
            case libcst.Attribute():
                holder = symbols.type_of(node.value, scope) or ""
                if holder in symbols.classes:
                    bindings = [binding for binding, _ in symbols.attribute_bindings(holder, node.attr.value)]
        return any(self._gives_async_today(binding) for binding in bindings)

    def _gives_async_today(self, binding: Binding) -> bool:
        match binding:
            case Received(function=function, position=position):
                annotated = function.parameters[position][1].annotation
                return annotated is not None and self._names_async(annotated.annotation, function.outer)
            case Assigned(annotation=annotation, scope=scope) if annotation is not None:
                return self._names_async(annotation, scope)
            case Assigned(value=value, scope=scope):
                return value is not None and self._is_async_today(value, scope)
            case Entered(context=context, scope=scope):
                return self._is_async_today(context, scope)
        return False

    def _names_async(self, annotation: libcst.BaseExpression, scope: Scope) -> bool:
        named = self._symbols.annotated_type(annotation, scope)
        return named is not None and any(self._symbols.is_subclass(named, cls) for cls in OWNERS)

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
        methods = [method_of(owner, func.attr.value, self._symbols.manifest) for owner in OWNERS.values()]
        if not any(method is not None and method.awaitable for method in methods):
            return
        value = self._symbols.origins.value(func.value, site.scope)
        if value.state == State.ASYNC and value.kind not in CONVERTED_OWNERS:
            self._add(site, "await", "session", func.attr.value, values=[value], is_untold=True)

    def _read_mixed(self, site: Site[libcst.Call]) -> None:
        """Add a method that is a coroutine of an object which is a sync one or an async one."""
        func = site.node.func
        if not isinstance(func, libcst.Attribute):
            return
        value = self._symbols.origins.value(func.value, site.scope)
        method = method_of(CONVERTED_OWNERS.get(value.kind or "", ""), func.attr.value, self._symbols.manifest)
        if is_mixed(value) and method is not None and (method.awaitable or site.node in self._entered):
            self._add(site, "await", "session", func.attr.value, values=[value], is_mixed=True)

    def _add_mixed(self, site: Site[libcst.Call], call: libcst.Call, target: str) -> None:
        """Add the objects of either kind, or that hold one, that a call passes to a function."""
        for node in given_to(call):
            for value in _inside(self._symbols.origins.value(node, site.scope)):
                if is_mixed(value):
                    source = node.value if is_any_item(node) else node  # type: ignore[attr-defined]
                    given = replace(site, node=source, anchor=source)
                    self._add(given, "await", "session", target, values=[value], is_mixed=True)
                    break

    def _read_entered(self, site: Site[libcst.BaseExpression]) -> None:
        """Add what ``with`` enters besides the methods of sessions, engines and connections."""
        node, scope = site.node, site.scope
        if not isinstance(node, libcst.Call) or not isinstance(node.func, libcst.Attribute):
            value = self._symbols.origins.entered(node, scope)
            if is_mixed(value):
                target = (value.kind or "").rpartition(".")[2]
                self._add(site, "enter", "session", target, values=[value], is_mixed=True)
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
        self._add_entered(site, target, value)
        if is_scope and callee is not None:
            self._add_factory(self._calls[node], callee, value)

    def _add_entered(self, site: Site[libcst.BaseExpression], target: str, value: Value) -> None:
        if self._is_started(site.node, site.scope) and site.node not in self._code.awaited:
            self._add_started(site, target, [value])
        else:
            self._add(site, "enter", "session", target, values=[value])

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

    def _read_handed(self) -> None:
        """Read what the functions that are passed on are given where they are called."""
        for reference in self._graph.references:
            call = call_made_of(reference, self._symbols, self._code)
            if call is None:
                continue
            scope = self._symbols.scope_named(reference.holder, reference.module)
            owner = self._symbols.function_of.get(scope)
            site = Site(call, reference.module, scope, owner, reference.node, reference.within)
            edge = CallEdge(reference.holder, reference.function, reference.module, reference.span, "unproven", call)
            self.handed.append(Handed(reference, edge, site))
            self._read_passed(site, [reference.function])

    def _read_passed(self, site: Site[libcst.Call], callees: Sequence[str]) -> None:
        """Note what a call passes to a function of the project, with the object whose method it calls."""
        found: set[CallSite] = set()
        call = call_in_thread(site.node, site.scope, self._symbols) or site.node
        values = {node: self._symbols.origins.value(node, site.scope) for node in given_to(call)}
        for node, value in values.items():
            found |= self._sites(value)
            if self._symbols.origins.holds_sync(node, site.scope):
                self.sync_calls.add(site.node)
        if found:
            self.passes[site.node] = frozenset(found)
        types = {node: self._symbols.type_of(node, site.scope) for node in values}
        if taken := frozenset().union(*(self._taken(value, site, types[node]) for node, value in values.items())):
            self.taken[site.node] = taken
        if site.node in self.sync_calls:
            parts = [part for node, value in values.items() for part in self._parts_of(node, value, types[node], site)]
            if not all(part.kind == "sync" for part in parts):
                self.both[site.node] = tuple(parts)
        for callee in callees:
            self._add_mixed(site, call, callee)
        if (sync := next((callee for callee in callees if callee in self._excluded), None)) is not None:
            self._add_consumer(site, "consumer", sync, [arg.value for arg in call.args])

    def _taken(self, value: Value, site: Site[libcst.CSTNode], type_: str | None = None) -> frozenset[str]:
        """Return the functions around some code whose callers give a session it uses, or one that an object has."""
        if not handed_to(value, site.caller):
            return frozenset()
        parts = [part for _, part in self._symbols.origins.sessions_in(value, type_) if part.state == State.ASYNC]
        return frozenset().union(*(handed_to(part, site.caller) for part in parts if not self._sites(part)))

    def _parts_of(
        self, node: libcst.BaseExpression, value: Value, type_: str | None, site: Site[libcst.CSTNode]
    ) -> Iterator[Part]:
        """Yield the sessions and the like that an argument is or has, in the order of the attributes."""
        for path, part in self._symbols.origins.sessions_in(value, type_):
            text = code_of(node) + "".join(name if name.startswith("[") else f".{name}" for name in path)
            made, place = self._source_of(value.cls or type_, path) if path else self._source(node, site.scope)
            yield Part(text, KINDS_OF_PARTS[part.state], self._sites(part), made, place)

    def _source(self, node: libcst.BaseExpression, scope: Scope) -> tuple[str, str]:
        """Return the call that makes the object of a variable, with the function or module it is in."""
        if not isinstance(node, libcst.Name):
            return "", ""
        _, bindings = self._symbols.possible_bindings(node.value, scope)
        return _made_by(bindings)

    def _source_of(self, cls: str | None, path: Sequence[str]) -> tuple[str, str]:
        """Return the same for an attribute of an object of a class."""
        if cls not in self._symbols.classes or len(path) > 1:
            return "", ""
        return _made_by([binding for binding, _ in self._symbols.attribute_bindings(cls or "", path[0])])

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


def handed_to(value: Value, holder: str) -> frozenset[str]:
    """Return the functions around the function ``holder`` whose callers give a value, or what it is made from."""
    found = (need.function for need in value.conditions if isinstance(need, GivenByCallers))
    return frozenset(name for name in found if holder.startswith(f"{name}.{LOCALS}."))


def connection_with_options(node: libcst.CSTNode) -> libcst.Call | None:
    """
    Return ``engine.connect()`` in ``engine.connect().execution_options(...)``, None for any other expression.

    An async connection takes options only once it is open, and ``async with`` cannot enter it then: the engine has to
    take them.
    """
    match node:
        case libcst.Call(
            func=libcst.Attribute(
                value=libcst.Call(func=libcst.Attribute(attr=libcst.Name(value="connect"))) as connect,
                attr=libcst.Name(value=names.OPTIONS),
            )
        ):
            return connect
    return None


def factories_of(value: Value, symbols: SymbolIndex) -> frozenset[CallSite]:
    """Return the places of the factories of kwik that a value comes from."""
    needs = [need for need in value.conditions if isinstance(need, FactorySite)]
    return frozenset(
        CallSite(need.scope.module, *astuple(symbols.span_of(need.scope.module, need.call))) for need in needs
    )


def code_of(node: libcst.CSTNode) -> str:
    """Return the source of a node on one line."""
    return " ".join(libcst.Module([]).code_for_node(node).split())


def _made_by(bindings: Iterable[Binding]) -> tuple[str, str]:
    """Return the first call that one of these gives the value of, with the function or module it is in."""
    for binding in bindings:
        if isinstance(binding, Assigned) and isinstance(binding.value, libcst.Call):
            return code_of(binding.value), binding.scope.name
    return "", ""


def _unentered(node: libcst.BaseExpression, name: str | None) -> str:
    """Return what takes the place of a ``with`` that enters a started connection."""
    node = node.with_changes(lpar=[], rpar=[])
    match node:
        case libcst.Call(func=libcst.Attribute(value=libcst.Call() as holder) as func):
            first = libcst.Await(holder, lpar=[libcst.LeftParen()], rpar=[libcst.RightParen()])
            node = node.with_changes(func=func.with_changes(value=first))
    text = f"await {code_of(node)}" if isinstance(node, libcst.Call) else code_of(node)
    return f"write `{text if name is None else f'{name} = {text}'}`, without a `with`"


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


def _coroutines(node: libcst.BaseExpression, *, is_many: bool = False) -> Iterable[libcst.BaseExpression]:
    """
    Yield the expressions that give the coroutines in an argument.

    When it is one with many of them, a call in its place gives a list of them and is none itself.
    """
    match node:
        case libcst.ListComp(elt=elt) | libcst.SetComp(elt=elt) | libcst.GeneratorExp(elt=elt):
            yield from _coroutines(elt)
        case libcst.List(elements=elements) | libcst.Tuple(elements=elements) | libcst.Set(elements=elements):
            for element in elements:
                yield from _coroutines(element.value, is_many=isinstance(element, libcst.StarredElement))
        case libcst.IfExp(body=left, orelse=right):
            yield from _coroutines(left, is_many=is_many)
            yield from _coroutines(right, is_many=is_many)
        case _ if not is_many or isinstance(node, libcst.Name):
            yield node


def _loads(code: libcst.CSTNode, name: str) -> set[libcst.Name]:
    """Return the places where some code reads a variable."""
    loads = _Loads(name)
    code.visit(loads)
    return loads.found


class _Loads(libcst.CSTVisitor):
    def __init__(self, name: str) -> None:
        super().__init__()
        self.found: set[libcst.Name] = set()
        self._name = name
        self._bound: set[libcst.CSTNode] = set()

    def visit_AssignTarget(self, node: libcst.AssignTarget) -> None:
        self._bound |= {node.target, *bound_names(node.target)}

    def visit_For(self, node: libcst.For) -> None:
        self._bound |= {node.target, *bound_names(node.target)}

    def visit_Attribute(self, node: libcst.Attribute) -> None:
        self._bound.add(node.attr)

    def visit_Arg(self, node: libcst.Arg) -> None:
        if node.keyword is not None:
            self._bound.add(node.keyword)

    def visit_Name(self, node: libcst.Name) -> None:
        if node.value == self._name and node not in self._bound:
            self.found.add(node)


def call_in_thread(call: libcst.Call, scope: Scope, symbols: SymbolIndex) -> libcst.Call | None:
    """
    Return the call that a thread makes, None when ``call`` starts none or does not show what the thread runs.

    It has the arguments of ``partial``, when the function is in one, with those of ``call``.
    """
    given = argument(call, 0, "func") if symbols.resolve(call.func, scope) in names.THREAD_OFFLOADS else None
    if given is None:
        return None
    args = [arg for arg in call.args if arg.value is not given]
    if isinstance(given, libcst.Call) and symbols.resolve(given.func, scope) == names.PARTIAL:
        function = argument(given, 0)
        if function is None:
            return None
        return libcst.Call(function, joined_arguments([arg for arg in given.args if arg.value is not function], args))
    return libcst.Call(given, args)


def joined_arguments(bound: Sequence[libcst.Arg], given: Sequence[libcst.Arg]) -> list[libcst.Arg]:
    """
    Return the arguments of the call that ``partial`` makes of those it has and those it is ``given``.

    What it has comes first, but for the named arguments, which come last and which it is given again.
    """
    again = {arg.keyword.value for arg in given if arg.keyword is not None}
    args = [*(arg for arg in bound if arg.keyword is None or arg.keyword.value not in again), *given]
    return sorted(args, key=lambda arg: arg.keyword is not None or arg.star == "**")


ANY = libcst.Name("_")
"""The index of an item that is not known, in the calls that are made here."""


def is_any_item(node: libcst.BaseExpression) -> bool:
    """Tell whether an expression is not in the source, and stands for any item of a container."""
    match node:
        case libcst.Subscript(slice=[libcst.SubscriptElement(slice=libcst.Index(value=value))]):
            return value is ANY
    return False


def _any_item(node: libcst.BaseExpression) -> libcst.BaseExpression:
    return libcst.Subscript(node, [libcst.SubscriptElement(libcst.Index(ANY))])


def call_made_of(reference: ValueReference, symbols: SymbolIndex, code: Code) -> libcst.Call | None:
    """
    Return the call that is made of a function which is passed on, with the arguments it is known to be given.

    They are those of ``partial``, which count wherever its result goes, and of what is known to call it at once, in a
    thread or later. None when there are none.
    """
    scope = symbols.scope_named(reference.holder, reference.module)
    node, call = reference.node, reference.call
    args: list[libcst.Arg] = []
    while call is not None and argument(call, 0) is node and symbols.resolve(call.func, scope) == names.PARTIAL:
        args += [arg for arg in call.args if arg.value is not node]
        node, call = call, code.receivers.get(call)
    if call is not None:
        args += _given_by(call, node, symbols.resolve(call.func, scope) or "")
    # The arguments that ``partial`` has come before those that it is called with, but for the named ones.
    args.sort(key=lambda arg: arg.keyword is not None or arg.star == "**")
    return libcst.Call(reference.node, args) if args else None


def _given_by(call: libcst.Call, function: libcst.BaseExpression, name: str) -> list[libcst.Arg]:  # noqa: PLR0911
    """Return the arguments with which ``call``, of what is called ``name``, calls the ``function`` it is given."""
    method = call.func.attr.value if isinstance(call.func, libcst.Attribute) else ""
    positional = [arg for arg in call.args if arg.keyword is None]
    place = next((place for place, arg in enumerate(positional) if arg.value is function), None)
    key = next((arg.keyword.value for arg in call.args if arg.keyword is not None and arg.value is function), None)
    others = [arg.value for arg in positional if arg.value is not function and not arg.star]
    if name in names.STARTED_THREADS:
        return _in_thread(call, names.STARTED_THREADS[name])
    if key == "key" and name in names.KEY_CALLERS:
        return [libcst.Arg(_any_item(other)) for other in others[:1]]
    if key == "key" and method == "sort" and isinstance(call.func, libcst.Attribute):
        return [libcst.Arg(_any_item(call.func.value))]
    if place is None:
        return []
    if names.PASSED_ITEMS.get(name) == place or (method == "map" and place == 0 and not name.startswith("builtins.")):
        return [libcst.Arg(_any_item(other)) for other in others]
    if name == names.PASSED_UNPACKED:
        return [libcst.Arg(_any_item(other), star="*") for other in others]
    if names.PASSED_ARGUMENTS.get(method) == place:
        return [arg for arg in call.args if arg not in positional[: place + 1]]
    return []


def _in_thread(call: libcst.Call, place: int) -> list[libcst.Arg]:
    """Return the arguments that ``Thread`` or ``Timer`` calls its function with."""
    args = argument(call, place + 1 if place else None, "args")
    kwargs = argument(call, place + 2, "kwargs")
    found = [libcst.Arg(args, star="*")] if args is not None else []
    return [*found, *([libcst.Arg(kwargs, star="**")] if kwargs is not None else [])]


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
