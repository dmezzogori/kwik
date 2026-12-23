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
from functools import cached_property, partial
from typing import TYPE_CHECKING, Literal

import libcst
import libcst.matchers as m

from kwik_migrate.convert import arguments, names
from kwik_migrate.convert.arguments import argument
from kwik_migrate.convert.calls import CallEdge, reference_to
from kwik_migrate.convert.decorators import Decorators
from kwik_migrate.convert.families import is_store_session
from kwik_migrate.convert.held import Held
from kwik_migrate.convert.inference import ENTER, ENTER_ASYNC, without_subscript
from kwik_migrate.convert.loaded_modules import ModuleReader, in_run_sync, is_read_with_async_for, through_run_sync
from kwik_migrate.convert.loops import CALL_FUNCTIONS, FOR_THE_LOOP, started_loop
from kwik_migrate.convert.resolve import (
    CONVERTED_OWNERS,
    OWNERS,
    Resolved,
    method_of,
    resolve_call,
    resolve_on_session,
    run_sync_callback,
)
from kwik_migrate.convert.scopes import LOCALS, Assigned
from kwik_migrate.convert.sites import Site, parts_of
from kwik_migrate.convert.sync_objects import listened, sync_need
from kwik_migrate.convert.values import ANYTHING, UNSETTLED, State, set_aside
from kwik_migrate.convert.values import Handed as GivenByCallers
from kwik_migrate.convert.values import Site as FactorySite

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping, Sequence
    from collections.abc import Set as AbstractSet

    from kwik_migrate.convert.calls import CallGraph, ValueReference
    from kwik_migrate.convert.held import Manager
    from kwik_migrate.convert.origins import Given
    from kwik_migrate.convert.scopes import Binding, RawFunction, Scope
    from kwik_migrate.convert.sites import Code
    from kwik_migrate.convert.sites import Use as ValueUse
    from kwik_migrate.convert.symbols import FunctionInfo, SymbolIndex
    from kwik_migrate.convert.values import Value, WithKind

Form = Literal["await", "enter"]
Target = Literal["kwik", "project", "session", "loop", "consumer", "maker", "started", "listener"]
Place = Literal["body", "lambda", "generator", "annotation", "run_sync"]
"""
The innermost code around a call: the ``body`` of its function, where a comprehension counts as well, or something in it
that cannot await. ``run_sync`` is a lambda that ``run_sync`` calls with a sync session.
"""

KEPT = {names.ENGINE: "engine", names.SESSIONMAKER: "session factory"}
"""What has no ``run_sync``, and may be kept for later by what gets it, as by a plugin that is added."""
GIVE_SYNC_ONE = "when it stays sync, give it {}; when it is `async def`, as after a conversion, await the call"
SET_THERE = (
    "set it in a function that gets the sync connection and runs the command of Alembic too, and have `run_sync` call "
    "that: `{}`"
)
CONNECTION_OF_ALEMBIC = m.Subscript(
    m.Attribute(attr=m.Name(names.ALEMBIC_ATTRIBUTES)),
    [m.SubscriptElement(m.Index(m.SimpleString(m.MatchIfTrue(lambda text: text[1:-1] == "connection"))))],
)
"""Where ``env.py`` finds the connection of the code that runs a command."""
ENTERED_TYPES = (names.SESSION, names.CONNECTION, names.ASYNC_SESSION, names.ASYNC_CONNECTION)
"""The classes whose objects ``with`` enters."""
KINDS_OF_PARTS: dict[State, Literal["sync", "async", "either"]] = {
    State.SYNC: "sync",
    State.ASYNC: "async",
    State.DOUBT: "either",
}
ENGINE_CONNECT = ("AsyncEngine", "connect")
"""The class and the name of the method that opens a connection, which ``with`` closes; a session keeps its own."""
NEED_ASYNC_WITH = frozenset({None, "async", "unknown"})
"""What ``async with`` may have to enter to get an async session: the session itself, or one of these managers."""
MAX_GIVEN = 64
"""How many kinds of values that calls give a function are read to tell what ``with`` enters there."""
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

    def has(self, other: CallSite) -> bool:
        """Tell whether ``other`` is the same place, or one inside it."""
        is_after = (self.line, self.column) <= (other.line, other.column)
        is_before = (other.end_line, other.end_column) <= (self.end_line, self.end_column)
        return self.module == other.module and is_after and is_before


@dataclass(frozen=True, eq=False)
class Use:
    """
    A call, or an object that ``with`` enters, that is async on conditions.

    A call of a function of the ``project`` gives a coroutine when that function is converted, one of a coroutine of
    ``kwik`` always. One of a ``session`` does when its session is async: each factory in ``needs`` is then rewritten.
    ``passes`` has the factories of the sessions that are given to a coroutine. A ``loop`` is a call as ``asyncio.run``,
    which fails where an event loop runs already, and has to be an ``await`` there. A ``consumer`` needs a sync engine,
    connection or session: the use fails when the one it is given is async. With ``may_be``, it is a function of a
    module that the code loads itself, and may be a coroutine. So does a ``maker``, which makes a sync session, or a
    factory of them, of whatever it is given. What is ``started`` is a connection that ``with`` enters
    and that ``async with`` cannot, since it is started already when it is async. A ``listener`` is put on an object
    that may be async, at ``site``: the ``target`` is its async class, and empty when it may be one or another.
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
    is_today: bool = False
    """The object is of an async class already, as one that an earlier run converted is, wherever the code runs."""
    runner: str | None = None
    """The function that is given the coroutine and runs it, or ``AWAITED_LATER``."""
    fix: str | None = None
    """What to do, when it is made of the code itself."""
    may_be: frozenset[str] | None = None
    """The functions of the project that one of a loaded module is, by the name of the module; None for no such one."""
    gets: str = ""
    """What such a function is given, as an entry says it: ``session or connection``, ``engine``."""
    is_offload: bool = False
    """The call runs a coroutine of ``kwik``, or of a ``session``, in a thread: it is replaced, not awaited."""

    is_called: bool = False
    """An ``await`` of the calls of its function starts it, unless that function becomes a coroutine."""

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
    """
    A call of a factory of kwik; ``needs`` are the ones it depends on in turn.

    One that ``is_stale`` is given an engine or session of an async class already.
    """

    site: CallSite
    code: Site[libcst.BaseExpression] = field(repr=False)
    name: str
    needs: frozenset[CallSite]
    is_stale: bool = False


@dataclass(frozen=True)
class Part:
    """
    A session, engine or connection that a call passes, or that an object it passes has.

    ``text`` is what gives it in the source, ``made`` the code that makes it, when that is in sight, and ``place`` the
    function or module with that code. It is of ``either`` kind when it has sources of both. ``attribute`` is the one
    of the object that has it, and empty when the call passes it itself, also in a container.
    """

    text: str
    kind: Literal["sync", "async", "either"]
    needs: frozenset[CallSite] = frozenset()
    made: str = ""
    place: str = ""
    attribute: str = ""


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
    listeners: tuple[Use, ...]
    """The listeners on an object that is or becomes async, or may: they need no ``await``, so they are no uses."""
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
    gives_async: frozenset[libcst.CSTNode]
    """Those of these calls that give an object of an async class, whatever this run converts."""
    handed: tuple[Handed, ...]
    """The calls that are made elsewhere of the functions that are passed on, when their arguments are known."""
    decorators: Decorators
    held: Held = field(repr=False)
    """What becomes of the coroutines that are not awaited where they are made."""
    managers: Mapping[libcst.CSTNode, Manager] = field(repr=False)
    """What becomes of the connections and transactions that are neither awaited nor entered there."""
    settled: frozenset[libcst.CSTNode] = field(repr=False)
    """What a plain ``with`` enters rightly, by what all calls in sight give, where an annotation allows both kinds."""
    returned: tuple[Use, ...] = field(repr=False)
    """Those that a function gives back, and that nothing in sight uses."""
    begun: tuple[Use, ...] = field(repr=False)
    """
    Those that only a plain ``with``, or what does the same, enters, of a session that the callers give.

    They are not awaited where they are made.
    """
    values: tuple[tuple[Use, ValueReference], ...] = field(repr=False)
    """The coroutines of kwik and of sessions that are named and not called, each with the place that does so."""
    unsure: tuple[ValueReference, ...] = field(repr=False)
    """The same for methods with the name of one of a session, an engine or a connection, of an unknown object."""
    entered: frozenset[libcst.CSTNode] = field(repr=False)
    """What ``async with`` enters in the source, with each part of it that may give the value."""
    symbols: SymbolIndex = field(repr=False)

    @property
    def run_by(self) -> Mapping[libcst.CSTNode, str]:
        """What runs the coroutine of a call it is given, by the call; a variable may hold it in between."""
        return self.held.runners

    def shares_session(self, call: libcst.Call, scope: Scope) -> bool:
        """Tell whether the call that a thread makes passes an object with a session, or is a method of one."""
        run, symbols = call_in_thread(call, scope, self.symbols), self.symbols
        given = [] if run is None else given_to(run)
        parts = [symbols.origins.sessions_in(symbols.origins.value(n, scope), symbols.type_of(n, scope)) for n in given]
        return any(part.state != State.SYNC for found in parts for _, part in found)

    def manager_of(self, site: Site[libcst.Call]) -> Manager:
        """Return what becomes of a context manager that a call gives, also one that ``await`` cannot start."""
        return self.managers.get(site.node) or self.held.manager(site)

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
        tuple(finder.listeners),
        finder.factories,
        frozenset(finder.sync_calls),
        finder.both,
        finder.taken,
        frozenset(finder.in_run_sync),
        finder.passes,
        frozenset(finder.gives_async),
        tuple(finder.handed),
        finder.decorators,
        finder.held,
        finder.managers,
        frozenset(finder.settled),
        tuple(finder.returned),
        tuple(finder.begun),
        tuple(finder.values),
        tuple(finder.unsure),
        frozenset(
            part for item in graph.code.entered if item.node in graph.code.awaited for part in parts_of(item.node)
        ),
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
        self.listeners: list[Use] = []
        self.factories: dict[CallSite, Factory] = {}
        self.sync_calls: set[libcst.CSTNode] = set()
        self.both: dict[libcst.CSTNode, tuple[Part, ...]] = {}
        self.taken: dict[libcst.CSTNode, frozenset[str]] = {}
        self.in_run_sync: set[libcst.CSTNode] = set()
        self.passes: dict[libcst.CSTNode, frozenset[CallSite]] = {}
        self.gives_async: set[libcst.CSTNode] = set()
        self.held = Held(symbols, graph)
        self.handed: list[Handed] = []
        self.decorators = Decorators(symbols, graph.code)
        self._modules = ModuleReader(symbols, graph.code)
        self._symbols = symbols
        self._graph = graph
        self._code = graph.code
        self._store_attributes = store_attributes
        self._more = more
        self._excluded = excluded
        self._calls = {site.node: site for site in graph.code.calls if not site.is_quoted}
        self._entered = {site.node for site in graph.code.entered}
        self._opened = {call for node in self._entered for call in connection_with_options(node)}
        """The calls of ``connect`` whose connection gets options before ``with`` enters it, with those of options."""
        self.managers: dict[libcst.CSTNode, Manager] = {}
        self.settled: set[libcst.CSTNode] = set()
        self.returned: list[Use] = []
        self.begun: list[Use] = []
        self.values: list[tuple[Use, ValueReference]] = []
        self.unsure: list[ValueReference] = []
        self._offloaded: set[libcst.CSTNode] = set()
        self._readers: dict[libcst.CSTNode, str] = {}
        self._callbacks: set[libcst.CSTNode] = set()
        self._known: frozenset[CallSite] = frozenset()
        self._factory_calls: dict[CallSite, FactorySite] = {}
        self._given: dict[RawFunction, Sequence[Given]] = {}

    def read(self) -> None:
        """Fill the tables."""
        for site in self._calls.values():
            self._read_consumer(site)
        self.held.read(self._calls.values(), AWAITED_LATER)
        self.in_run_sync = {node for node, site in self._calls.items() if not self._callbacks.isdisjoint(site.within)}
        for site in self._calls.values():
            self._read_call(site)
        self._find_handed()
        for entered in self._code.entered:
            if (manager := self._async_manager(entered)) is not None:
                self._add(entered, "enter", "kwik", manager)  # like one of kwik, it needs no session to be async
            else:
                self._read_entered(entered)
        for named in self._code.named:
            self._read_value(*named)
        for stored in self._code.stored:
            self._read_set(*stored)
        self._read_given()

    def _read_given(self) -> None:
        """Read what calls pass, and what makes a session without a type that shows it."""
        callees: dict[libcst.CSTNode, list[str]] = {}
        for edge in self._graph.edges:
            if edge.kind in {"call", "unproven", "thread"}:
                callees.setdefault(edge.node, []).append(edge.callee)
        for node, site in self._calls.items():
            if node in callees:
                self._read_passed(site, callees[node])
        for handed in self.handed:
            self._read_passed(handed.site, [handed.edge.callee])
        for own, need in list(self._factory_calls.items()):
            # No type shows that it makes a session, or only a caller does that passes it a factory.
            site = self._calls[need.call]
            needs = self._sites(self._symbols.origins.value(site.node, site.scope)) - {own}
            self.factories.setdefault(own, Factory(own, site, need.factory, needs))

    def _at(self, site: Site[libcst.CSTNode], node: libcst.CSTNode | None = None) -> CallSite:
        """Return where a site is, or a ``node`` of its module; the source does not have each call, but its anchor."""
        span = self._symbols.span_of(site.module, node or site.anchor)
        return CallSite(site.module, *astuple(span))

    # -- around a call -----------------------------------------------------------------------------------------

    def _read_consumer(self, site: Site[libcst.Call]) -> None:
        """Note what a call does with the generator expressions and lambdas it is given."""
        call = site.node
        name = self._symbols.resolve(call.func, site.scope) or ""
        method = call.func.attr.value if isinstance(call.func, libcst.Attribute) else ""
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
        values: Iterable[Value] = (),
        passes: frozenset[CallSite] = frozenset(),
        is_untold: bool = False,
        is_mixed: bool = False,
        is_today: bool = False,
        fix: str | None = None,
        may_be: frozenset[str] | None = None,
        gets: str = "",
        is_offload: bool = False,
        is_called: bool = False,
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
                is_today=is_today,
                runner=self.held.runners.get(site.node),
                fix=fix,
                may_be=may_be,
                gets=gets,
                is_offload=is_offload,
                is_called=is_called,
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

    @cached_property
    def _run_elsewhere(self) -> set[libcst.BaseExpression]:
        """The lambdas that a thread or an executor runs: they may start an event loop, since none runs there."""
        found = set()
        for site in self._code.calls:
            if any(isinstance(arg.value, libcst.Lambda) for arg in site.node.args):
                resolve = partial(self._symbols.resolve, scope=site.scope)
                made = arguments.run_elsewhere(site.node, resolve)
                made = made or arguments.call_in_started_thread(site.node, resolve)
                found |= set() if made is None else {made.func}
        return found

    def _read_call(self, site: Site[libcst.Call]) -> None:
        call, scope = site.node, site.scope
        self._read_factory(site)
        starter = started_loop(call, scope, self._symbols)
        if starter is not None and self._run_elsewhere.isdisjoint(site.within):
            self._add(site, "await", "loop", starter)
        self._read_sync_object(site)
        self._read_offload(site)
        self._read_listener(site)
        found = self._resolved(site)
        if found is None:
            if (callee := self._decorated(site)) is not None:
                self._add(site, "await", "project", callee.name, passes=self._passed(call, scope))
            elif not self._read_choice(site):
                self._read_untold(site)
                self._read_mixed(site)
            return
        if found.kind == "project":
            self._add(site, "await", "project", found.target, passes=self._passed(call, scope))
        elif found.kind == "kwik":
            if call in self._more or self._symbols.manifest.is_coroutine(found.target):
                self._add_mixed(site, call, found.target)
                self._add(site, "await", "kwik", found.target, passes=self._passed(call, scope))
        elif found.owner is not None:
            self._read_session_method(site, found.owner, found.target)

    def _read_choice(self, site: Site[libcst.Call]) -> bool:
        """Add a call of one of several coroutines, as in ``(t.rollback if failed else t.commit)()``, if all are."""
        choices = (libcst.IfExp, libcst.BooleanOperation, libcst.NamedExpr)
        if not isinstance(site.node.func, choices):
            return False
        parts = [part for part in parts_of(site.node.func) if not isinstance(part, choices)]
        found = [self._resolved(replace(site, node=site.node.with_changes(func=part))) for part in parts]
        kwik = [one.target for one in found if one is not None and one.kind == "kwik"]
        methods = [f"{one.owner}.{one.target}" for one in found if one is not None and one.kind == "session_awaitable"]
        if len(kwik) == len(parts) and all(map(self._symbols.manifest.is_coroutine, kwik)):
            self._add(site, "await", "kwik", kwik[0], passes=self._passed(site.node, site.scope))
        elif len(methods) == len(parts) and names.OPENS not in methods:
            holders = [part.value for part in parts if isinstance(part, libcst.Attribute)]
            values = [self._symbols.origins.value(holder, site.scope) for holder in holders]
            self._add(site, "await", "session", methods[0], values=values)
        else:
            return False
        return True

    def _read_session_method(self, site: Site[libcst.Call], owner: str, method: str) -> None:
        """Add the call of a method of a session, engine, connection or transaction that is async."""
        call = site.node
        known = method_of(owner, method, self._symbols.manifest)
        func, scope = self._symbols.callee(call.func, site.scope)
        if known is None or not isinstance(func, libcst.Attribute):
            return
        if call in self._opened:
            return  # ``async with`` opens what gives it the options
        target, values = f"{owner}.{method}", [self._symbols.origins.value(func.value, scope)]
        is_today = self._symbols.origins.is_async_today(func.value, scope)
        is_manager = known.context_manager or bool(connection_with_options(call))
        if is_manager and call in self._entered:
            self._add(site, "enter", "session", target, values=values, is_today=is_today)
        elif self._gives_started(call, owner, method):
            self._add_started(site, target, values)
        elif known.awaitable or (owner != "AsyncEngine" and known.context_manager):
            manager = None
            if known.context_manager:
                manager = self.managers[call] = "used" if call in self._code.awaited else self.held.manager(site)
            is_left = manager in {"started", "entered", "kept"} or (manager == "lost" and not known.awaitable)
            is_left = is_left or (manager is not None and self._is_of_entered_fixture(site))
            self._add(site, "await", "session", target, values=values, is_called=manager == "called", is_today=is_today)
            if is_left:
                use, is_given = self.uses.pop(), GivenByCallers(site.caller) in values[0].conditions
                self.begun += [use] if is_given and manager in {"entered", "kept"} else []
                self.returned += [use] if manager == "kept" else []

    def _is_of_entered_fixture(self, site: Site[libcst.Call]) -> bool:
        """Tell whether a fixture gives what a call makes to ``async with``, which only opens one that is not open."""
        function = self._symbols.raw_functions.get(site.scope)
        is_entered = function is not None and function in self._entered_fixtures
        return is_entered and any(value is site.node for value in self.held.given_by(function))

    @cached_property
    def _entered_fixtures(self) -> set[RawFunction | None]:
        """The fixtures of which ``async with`` enters the value in each function that requests them."""
        symbols, awaited = self._symbols, self._code.awaited
        items = [site for site in self._code.entered if isinstance(site.node, libcst.Name) and site.node in awaited]
        entered = {(site.scope, libcst.ensure_type(site.node, libcst.Name).value) for site in items}
        found: dict[RawFunction | None, set[bool]] = {}
        for scope, function in symbols.raw_functions.items() if entered else ():
            for name in symbols.fixture_parameters(function):
                for one in symbols.fixtures_filling(function, name):
                    if one is not None:
                        found.setdefault(one.function, set()).add((scope, name) in entered)
        return {function for function, are_entered in found.items() if are_entered == {True}}

    def _read_offload(self, site: Site[libcst.Call]) -> None:
        """
        Add a coroutine of kwik, or of a session, that a call runs in a thread and that is named there.

        For the functions of the project, the graph of the calls has the thread. One that an executor runs has its place
        where it is named, since nothing awaits it there.
        """
        call = call_in_thread(site.node, site.scope, self._symbols)
        if call is None and (call := self._call_in_executor(site)) is not None:
            site = replace(site, node=call.func, anchor=call.func)
        found = None if call is None else self._resolved(replace(site, node=call))
        if call is None or found is None:
            return
        self._offloaded.add(call.func)
        if found.kind == "kwik" and self._symbols.manifest.is_coroutine(found.target):
            self._add_mixed(site, call, found.target)
            self._add(site, "await", "kwik", found.target, passes=self._passed(call, site.scope), is_offload=True)
        elif found.kind == "session_awaitable" and isinstance(call.func, libcst.Attribute):
            values = [self._symbols.origins.value(call.func.value, site.scope)]
            self._add(site, "await", "session", f"{found.owner}.{found.target}", values=values, is_offload=True)

    def _read_value(self, site: Site[libcst.BaseExpression], how: ValueUse, call: libcst.Call | None) -> None:
        """
        Add a coroutine of kwik, or of a session, that is named and not called: something else calls it.

        One that a thread runs is an offload, and a variable that has one is followed by the calls of the variable.
        """
        is_method = isinstance(site.node, libcst.Attribute)
        name = None if is_method else self._symbols.resolve(site.node, site.scope)
        if site.is_quoted or site.node in self._offloaded or self._code.is_bound(site.node):
            return
        if not is_method and not self._symbols.manifest.is_coroutine(name or ""):
            return
        found = self._resolved(replace(site, node=libcst.Call(site.node)))
        if found is None and isinstance(site.node, libcst.Attribute):
            method = site.node.attr.value
            known = (method_of(owner, method, self._symbols.manifest) for owner in CONVERTED_OWNERS.values())
            if any(one is not None and one.awaitable for one in known):
                self.unsure.append(reference_to(method, site, how, call, self._code, self._symbols))
        if found is None or (found.kind == "kwik" and not self._symbols.manifest.is_coroutine(found.target)):
            return
        if found.kind not in {"kwik", "session_awaitable"}:
            return
        of_session = found.kind == "session_awaitable" and isinstance(site.node, libcst.Attribute)
        values = [self._symbols.origins.value(site.node.value, site.scope)] if of_session else []
        target = f"{found.owner}.{found.target}" if of_session else found.target
        self._add(site, "await", "session" if of_session else "kwik", target, values=values)
        reference = reference_to(target, site, how, call, self._code, self._symbols)
        self.values.append((self.uses.pop(), reference))

    def _call_in_executor(self, site: Site[libcst.Call]) -> libcst.Call | None:
        return arguments.call_in_executor(site.node, lambda node: self._symbols.resolve(node, site.scope))

    # -- started connections -----------------------------------------------------------------------------------

    def _gives_started(self, call: libcst.Call, owner: str, method: str) -> bool:
        """Tell whether ``with`` enters what a coroutine gives, which is a connection that is started already."""
        is_plain = call in self._entered and call not in self._code.awaited
        return is_plain and (owner, method) in names.STARTED_CONNECTIONS

    def _add_started(self, site: Site[libcst.BaseExpression], target: str, values: Iterable[Value]) -> None:
        """Add a connection that is started already by the time that ``with`` enters it."""
        name = next((alias for item, alias in self._code.aliases if item is site.node), None)
        is_own = any(made == ENGINE_CONNECT for _, made in self._connections(site.node, site.scope))
        fix = _unentered(site.node, name, is_own=is_own)
        self._add(site, "enter", "started", target, values=values, fix=fix)

    def _is_started(self, node: libcst.BaseExpression, scope: Scope) -> bool:
        """
        Tell whether a connection is started already, by a coroutine that gives it or by the ``await`` that it gets.

        The ``with`` of one that starts it itself is right.
        """
        return any(
            made in names.STARTED_CONNECTIONS or self.managers.get(call) in {"used", "lost"}
            for call, made in self._connections(node, scope)
        )

    def _connections(
        self, node: libcst.BaseExpression, scope: Scope, seen: frozenset[libcst.CSTNode] = frozenset()
    ) -> Iterator[tuple[libcst.Call, tuple[str, str]]]:
        """
        Yield the calls that may give a connection, each with the class and the name of the method.

        It may come through variables, attributes and functions of the project, and be one with other options.
        """
        if node in seen:
            return
        symbols = self._symbols
        made: list[tuple[libcst.BaseExpression | None, Scope]] = []
        match node:
            case libcst.Await(expression=inner):
                made = [(inner, scope)]
            case libcst.Call(func=func):
                if isinstance(func, libcst.Attribute):
                    owner = CONVERTED_OWNERS.get(symbols.origins.value(func.value, scope).kind or "") or ""
                    method = owner, func.attr.value
                    if method == ENGINE_CONNECT or method in names.STARTED_CONNECTIONS:
                        yield node, method
                    made = [(func.value, scope)] if method == ("AsyncConnection", names.OPTIONS) else []
                made += [(value, r.scope) for r in symbols.definitions_behind(func, scope) for value in r.returned]
            case libcst.Name(value=name):
                _, bindings = symbols.possible_bindings(name, scope)
                made = [(one.value, one.scope) for one in bindings if isinstance(one, Assigned)]
            case libcst.Attribute(value=holder, attr=libcst.Name(value=name)):
                bindings = [one for one, _ in symbols.attribute_bindings(symbols.type_of(holder, scope) or "", name)]
                made = [(one.value, one.scope) for one in bindings if isinstance(one, Assigned)]
        for value, at in made:
            if value is not None:
                yield from self._connections(value, at, seen | {node})

    # -- sync objects ------------------------------------------------------------------------------------------

    def _read_listener(self, site: Site[libcst.Call]) -> None:
        """Note the object that a listener is put on, when it may become an async one, which has no events."""
        target = listened(site.node, site.scope, self._symbols)
        if target is None or self._code.is_bound(target):
            return
        value = self._symbols.origins.value(target, site.scope)
        cls = CONVERTED_OWNERS.get(value.kind or "", "")
        is_one = cls in names.SYNC_MEMBERS or value.kind in UNSETTLED
        if is_mixed(value) or (value.state == State.ASYNC and is_one):
            is_today = self._symbols.origins.is_async_today(target, site.scope)
            self._add(site, "await", "listener", cls, values=[value], is_mixed=is_mixed(value), is_today=is_today)
            self.listeners.append(replace(self.uses.pop(), site=self._at(site, target)))

    def _read_sync_object(self, site: Site[libcst.Call]) -> None:
        """Add a call of a library that needs a sync engine, connection or session and is given another one."""
        need = sync_need(site.node, site.scope, self._symbols)
        if need is not None:
            # A lambda in ``run_sync`` gets the sync connection, whatever a variable of its name is.
            given = [one for one in need.given if not self._code.is_bound(one)]
            self._add_consumer(site, need.kind, need.target, given)
        elif site.node not in self._code.awaited and site.node not in self.held.runners:
            self._read_loaded(site)

    def _read_loaded(self, site: Site[libcst.Call]) -> None:
        """
        Add the call of a function of a module that the code loads itself, when it gets an async object.

        An engine or a session factory counts only where this run makes it async, since right code of 2.0 gives one to
        a plugin. So a second run says nothing more of one that the first has made async.
        """
        given = [arg.value for arg in site.node.args if not arg.star and not self._code.is_bound(arg.value)]
        values = {one: self._symbols.origins.value(one, site.scope) for one in given}
        found = [one for one, value in values.items() if value.state == State.ASYNC]
        found = [
            one for one in found if values[one].kind not in KEPT or not self._is_async_now(one, values[one], site.scope)
        ]
        if not found or (site.owner is not None and is_read_with_async_for(site.node, site.owner.node)):
            return
        if loaded := self._modules.loaded(site.node.func, site.scope):
            func = without_subscript(site.node.func)
            target = func.attr.value if isinstance(func, libcst.Attribute) else code_of(func)
            gets, fix = _for_loaded(site.node, {one: KEPT.get(values[one].kind or "") for one in found})
            may_be = self._modules.functions(loaded, func)
            self._add_consumer(site, "consumer", target, found, fix=fix, may_be=may_be, gets=gets)

    def _is_async_now(self, node: libcst.BaseExpression, value: Value, scope: Scope) -> bool:
        """
        Tell whether an object is of an async class before this run, also one that a parameter with that class gets.

        A fixture of kwik has its class of 2.0 here, and a plain test that does not annotate it may be one of 1.x.
        """
        functions, type_ = self._symbols.functions, self._symbols.type_of(node, scope)
        givers = [functions.get(one.function) for one in value.conditions if isinstance(one, GivenByCallers)]
        plain = [one for info in givers if info is not None and not info.is_async for one in info.parameters]
        is_of_kwik = any(one.fixture and one.annotation is None and one.type == type_ for one in plain)
        is_named = self._symbols.origins.is_async_class(type_) and not is_of_kwik
        # Without a class, as what a dependency gives, it becomes async only where this run rewrites what makes it.
        is_made = type_ not in names.ANY_OBJECT or any(isinstance(one, FactorySite) for one in value.conditions)
        return is_named or not is_made or self._symbols.origins.is_async_today(node, scope)

    def _read_set(self, target: libcst.BaseExpression, site: Site[libcst.BaseExpression]) -> None:
        """Add an async connection that is set for the ``env.py`` of Alembic, which is sync code."""
        if m.matches(target, CONNECTION_OF_ALEMBIC):
            holder = libcst.ensure_type(libcst.ensure_type(target, libcst.Subscript).value, libcst.Attribute)
            if self._symbols.type_of(holder.value, site.scope) in {None, names.ALEMBIC_CONFIG}:
                is_engine = self._symbols.origins.value(site.node, site.scope).kind == names.ENGINE
                fix = SET_THERE.format(in_run_sync(libcst.Name("connection") if is_engine else site.node, "..."))
                at = replace(site, node=target, anchor=target)
                self._add_consumer(at, "consumer", names.ALEMBIC_ATTRIBUTES, [site.node], fix=fix)

    def _add_consumer(  # noqa: PLR0913
        self,
        site: Site[libcst.BaseExpression],
        kind: Target,
        target: str,
        given: Iterable[libcst.BaseExpression],
        *,
        fix: str | None = None,
        may_be: frozenset[str] | None = None,
        gets: str = "",
    ) -> None:
        """Add a call that needs a sync object, when one of those it is ``given`` is async, or becomes it."""
        given = (node for node in given if not self._code.is_bound(node))
        values = {node: self._symbols.origins.value(node, site.scope) for node in given}
        found = [node for node, value in values.items() if value.state == State.ASYNC]
        if found:
            is_today = any(self._symbols.origins.is_async_today(node, site.scope) for node in found)
            passed = [values[node] for node in found]
            self._add(site, "await", kind, target, values=passed, is_today=is_today, fix=fix, may_be=may_be, gets=gets)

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
        is_open = value.kind != ANYTHING or func.attr.value in names.ONLY_OF_ENGINES
        if value.state == State.ASYNC and is_open and value.kind not in CONVERTED_OWNERS:
            self._add(site, "await", "session", func.attr.value, values=[value], is_untold=True)

    def _read_mixed(self, site: Site[libcst.Call]) -> None:
        """Add a method that is a coroutine of an object which is a sync one or an async one."""
        func = site.node.func
        if not isinstance(func, libcst.Attribute):
            return
        value = self._symbols.origins.value(func.value, site.scope)
        method = method_of(CONVERTED_OWNERS.get(value.kind or "", ""), func.attr.value, self._symbols.manifest)
        if is_mixed(value) and method is not None and (method.awaitable or site.node in self._entered):
            is_today = self._symbols.origins.may_be_async_today(func.value, site.scope)
            self._add(site, "await", "session", func.attr.value, values=[value], is_mixed=True, is_today=is_today)

    def _add_mixed(self, site: Site[libcst.Call], call: libcst.Call, target: str) -> None:
        """Add the objects of either kind, or that hold one, that a call passes to a function."""
        for node in given_to(call):
            for value in _inside(self._symbols.origins.value(node, site.scope)):
                if is_mixed(value):
                    source = node.value if is_any_item(node) else node  # type: ignore[attr-defined]
                    given = replace(site, node=source, anchor=source)
                    self._add(given, "await", "session", target, values=[value], is_mixed=True)
                    break

    def _read_entered(self, site: Site[libcst.BaseExpression]) -> None:  # noqa: C901
        """
        Add what ``with`` enters besides the methods of sessions, engines and connections.

        A context manager that gives an async session stays in a plain ``with``, which is all that can enter it.
        """
        node, scope = site.node, site.scope
        entered = self._entered_there(node, scope)
        is_manager = entered.isdisjoint(NEED_ASYNC_WITH)
        if is_manager and not isinstance(node, libcst.Call):
            return
        if not isinstance(node, libcst.Call) or not isinstance(node.func, libcst.Attribute):
            value = self._symbols.origins.entered(node, scope)
            if is_mixed(value):
                target = (value.kind or "").rpartition(".")[2]
                is_today = self._symbols.origins.may_be_async_today(node, scope)
                self._add(site, "enter", "session", target, values=[value], is_mixed=True, is_today=is_today)
                return
        callee = self._symbols.resolve(node.func, scope) if isinstance(node, libcst.Call) else None
        type_ = self._symbols.type_of(node, scope)
        is_scope = callee in SYNC_SESSION_CONTEXTS
        if callee in names.GIVE_THEIR_ARGUMENT or (is_scope and node in self._code.awaited):
            return  # the first ones are right in a plain ``with``, and the others have the same name in 2.0
        is_untold = type_ in names.ANY_OBJECT | names.CONTEXT_MANAGER_TYPES
        if is_untold and not is_scope and not is_manager:
            type_ = self._symbols.origins.entered(node, scope).kind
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
        is_certain = "sync" not in entered and (entered <= {None, "async", "both"} or not is_untold or is_scope)
        if is_certain or node in self._code.awaited:
            self._add_entered(site, target, value)
        else:
            is_today = self._symbols.origins.may_be_async_today(node, scope)
            self._add(site, "enter", "session", target, values=[value], is_untold=True, is_today=is_today)
        if is_scope and callee is not None:
            self._add_factory(self._calls[node], callee, value)

    def _entered_there(self, node: libcst.BaseExpression, scope: Scope) -> frozenset[WithKind | None]:
        """
        Return what ``with`` enters, by its value and by what the calls in sight give the functions around it.

        An annotation says the same for every call, and one of them may contradict it. When it allows a session and a
        context manager, the plain ``with`` is right if all of the calls give something that this enters.
        """
        origins = self._symbols.origins
        value = origins.value(node, scope)
        if value.kind is None or (
            isinstance(node, libcst.Call) and origins.value(node.func, scope).kind != names.SESSIONMAKER
        ):
            return value.entered
        given: list[frozenset[WithKind | None]] = []
        around: Scope | None = scope
        while around is not None:
            function = self._symbols.raw_functions.get(around)
            # An item of a container that is annotated does not say that the callers give it.
            is_given = not value.conditions or (function and GivenByCallers(function.name) in value.conditions)
            if function is not None and is_given:
                given += [
                    self._ways_into(origins.value_for(node, scope, one)) for one in self._given_by_calls(function)
                ]
            around = around.parent
        found = frozenset().union(*given)
        is_settled = len(value.entered) > 1 and bool(given) and all(given) and found.isdisjoint(NEED_ASYNC_WITH)
        if is_settled:
            self.settled.add(node)
        return found if is_settled else found | value.entered

    def _ways_into(self, value: Value) -> frozenset[WithKind | None]:
        """Return what ``with`` enters for a value that a call gives, nothing when that is not known."""
        if value.kind is not None:
            return value.entered - {"unknown"}
        symbols, cls = self._symbols, value.cls or ""
        is_sync, is_async = (symbols.find_method(cls, one) in symbols.functions for one in (ENTER, ENTER_ASYNC))
        return frozenset({"sync"} if is_sync and not is_async else ())

    def _given_by_calls(self, function: RawFunction) -> Sequence[Given]:
        """
        Return what the calls in sight give a function, each kind of values once.

        What a test gives code of the application does not count: it may be a fake.
        """
        if function in self._given:
            return self._given[function]
        self._given[function] = ()  # one that calls itself gives it nothing else
        origins, tests = self._symbols.origins, self._symbols.test_modules
        found: dict[Given, None] = {}
        for site in self._callers.get(function.name, ()):
            if site.module in tests and function.scope.module not in tests:
                continue
            caller = self._symbols.raw_functions.get(site.scope)
            values = origins.passed(function, site.node, site.scope)
            is_open = any(caller and GivenByCallers(caller.name) in value.conditions for _, value in values)
            around = self._given_by_calls(caller) if caller is not None and is_open else ()
            for given in around or [()]:
                values = origins.passed(function, site.node, site.scope, given)
                found[tuple((name, set_aside(value, (name,), {})) for name, value in values)] = None
        self._given[function] = [*found][:MAX_GIVEN]
        return self._given[function]

    @cached_property
    def _callers(self) -> dict[str, list[Site[libcst.Call]]]:
        """The calls in sight of each function, as it gets them."""
        found: dict[str, list[Site[libcst.Call]]] = {}
        for edge in self._graph.edges:
            if edge.kind in {"call", "unproven", "thread"} and edge.node in self._calls:
                site = self._calls[edge.node]
                call = call_in_thread(site.node, site.scope, self._symbols) or site.node
                found.setdefault(edge.callee, []).append(replace(site, node=call))
        for handed in self.handed:
            found.setdefault(handed.edge.callee, []).append(handed.site)
        return found

    def _async_manager(self, site: Site[libcst.BaseExpression]) -> str | None:
        """
        Return what makes an object of the project one that only ``async with`` enters, when that is certain.

        It is a function under ``asynccontextmanager``, or the ``__aenter__`` of a class without ``__enter__``. Not
        certain is the context manager of such a function that a helper returns, that an attribute has, or that comes
        from one of two branches: when its value shows that it gives an async session, ``_read_entered`` writes ``async
        with`` all the same, and ``report_calls`` has an entry for any other. Nor is an object of a class with a base
        outside the project, which may have ``__enter__``: that has none.
        """
        if (manager := self._symbols.async_manager(site.node, site.scope)) is not None:
            return manager[2]
        cls = self._symbols.type_of(site.node, site.scope)
        return None if cls is None else self._symbols.async_entry(cls)

    def _add_entered(self, site: Site[libcst.BaseExpression], target: str, value: Value) -> None:
        if self._is_started(site.node, site.scope) and site.node not in self._code.awaited:
            is_call = isinstance(site.node, libcst.Call)
            self._add_started(site, f"{code_of(site.node.func)}(...)" if is_call else code_of(site.node), [value])
        else:
            is_today = self._symbols.origins.is_async_today(site.node, site.scope)
            self._add(site, "enter", "session", target, values=[value], is_today=is_today)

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

    def _find_handed(self) -> None:
        """Find the calls that are made elsewhere of the functions that are passed on."""
        for reference in self._graph.references:
            call = call_made_of(reference, self._symbols, self._code)
            if call is None:
                continue
            scope = self._symbols.scope_named(reference.holder, reference.module, reference.span)
            owner = self._symbols.function_of.get(scope)
            site = Site(call, reference.module, scope, owner, reference.node, reference.within)
            edge = CallEdge(reference.holder, reference.function, reference.module, reference.span, "unproven", call)
            self.handed.append(Handed(reference, edge, site))

    def _read_passed(self, site: Site[libcst.Call], callees: Sequence[str]) -> None:  # noqa: C901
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
        if any(self._symbols.origins.is_async_today(node, site.scope) for node in values):
            self.gives_async.add(site.node)
        types = {node: self._symbols.type_of(node, site.scope) for node in values}
        if taken := frozenset().union(*(self._taken(value, site, types[node]) for node, value in values.items())):
            self.taken[site.node] = taken
        if site.node in self.sync_calls:
            parts = [part for node, value in values.items() for part in self._parts_of(node, value, types[node], site)]
            has_one = any(value.is_sync for value in values.values())
            if not has_one and parts and all(part.kind == "async" for part in parts):
                self.sync_calls.remove(site.node)  # only a method makes a sync one, for what calls that
            elif not all(part.kind == "sync" for part in parts):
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
            attribute = next((name for name in reversed(path) if not name.startswith("[")), "")
            yield Part(text, KINDS_OF_PARTS[part.state], self._sites(part), made, place, attribute)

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
        if name == names.PARTIAL and call.args:
            name = symbols.resolve(call.args[0].value, site.scope) or ""
            if names.FACTORY_RESULTS.get(name) not in names.MAKERS:
                return
        if name not in names.FACTORY_RESULTS:
            if symbols.type_of(call.func, site.scope) != names.SESSIONMAKER:
                return
            name = names.SESSIONMAKER
        value = symbols.origins.value(call, site.scope)
        if any(isinstance(need, FactorySite) and need.call is call for need in value.conditions):
            self._add_factory(site, name, value)

    def _add_factory(self, site: Site[libcst.Call], name: str, value: Value) -> None:
        own = self._at(site)
        given = given_to(site.node) if isinstance(site.node, libcst.Call) else []
        is_stale = any(self._symbols.origins.is_async_today(node, site.scope) for node in given)
        self.factories[own] = Factory(own, site, name, self._sites(value) - {own}, is_stale=is_stale)


def handed_to(value: Value, holder: str) -> frozenset[str]:
    """Return the functions around the function ``holder`` whose callers give a value, or what it is made from."""
    found = (need.function for need in value.conditions if isinstance(need, GivenByCallers))
    return frozenset(name for name in found if holder.startswith(f"{name}.{LOCALS}."))


def connection_with_options(node: libcst.CSTNode) -> tuple[libcst.Call, ...]:
    """
    Return what is before the last options in ``engine.connect().execution_options(...)``: nothing in any other call.

    An async connection takes options only once it is open, and ``async with`` cannot enter it then: the engine has to
    take them. They may be given in several calls, of which the last one of these is ``engine.connect()``.
    """
    match node:
        case libcst.Call(func=libcst.Attribute(value=libcst.Call() as holder, attr=libcst.Name(value=names.OPTIONS))):
            if m.matches(holder.func, m.Attribute(attr=m.Name("connect"))):
                return (holder,)
            others = connection_with_options(holder)
            return (holder, *others) if others else ()
    return ()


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


def _unentered(node: libcst.BaseExpression, name: str | None, *, is_own: bool) -> str:
    """Return what takes the place of a ``with`` that enters a started connection, and closes one of its own."""
    node = node.with_changes(lpar=[], rpar=[])
    match node:
        case libcst.Call(func=libcst.Attribute(value=libcst.Call() as holder) as func):
            first = libcst.Await(holder, lpar=[libcst.LeftParen()], rpar=[libcst.RightParen()])
            node = node.with_changes(func=func.with_changes(value=first))
    text, is_call = code_of(node), isinstance(node, libcst.Call)
    if not is_call and name is None:
        by_hand = f", and close the connection by hand with `await {text}.close()`" if is_own else ""
        return f"leave the `with` out{by_hand}"
    name = "connection" if name is None and is_own else name
    text = f"await {text}" if is_call else text
    written = f"write `{text if name is None else f'{name} = {text}'}`, without a `with`"
    return f"{written}, and close it with `await {name}.close()`" if is_own else written


def _for_loaded(call: libcst.Call, found: Mapping[libcst.BaseExpression, str | None]) -> tuple[str, str]:
    """Return what a function of a loaded module gets, each with its kind in ``KEPT`` or None, and what to do."""
    first = next((one for one, kind in found.items() if kind is None), None)
    instead = {kind: f"a sync {kind} of its own" for kind in found.values() if kind is not None}
    if first is not None:
        instead = {"session or connection": f"the sync one, as with `{through_run_sync(call, first)}`"} | instead
    return " and an async ".join(instead), GIVE_SYNC_ONE.format(" and ".join(instead.values()))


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


def call_in_thread(call: libcst.Call, scope: Scope, symbols: SymbolIndex) -> libcst.Call | None:
    """Return the call that a thread makes, None when ``call`` starts none or does not show what the thread runs."""
    return arguments.call_in_thread(call, lambda node: symbols.resolve(node, scope))


ANY = libcst.Name("_")
"""The index of an item that is not known, in the calls that are made here."""


def is_any_item(node: libcst.BaseExpression) -> bool:
    """Tell whether an expression is not in the source, and stands for any item of a container."""
    match node:
        case libcst.Subscript(slice=[libcst.SubscriptElement(slice=libcst.Index(value=value))]):
            return value is ANY
    return False


def any_item(node: libcst.BaseExpression) -> libcst.BaseExpression:
    """Return an expression that stands for any item of a container."""
    return libcst.Subscript(node, [libcst.SubscriptElement(libcst.Index(ANY))])


def call_made_of(reference: ValueReference, symbols: SymbolIndex, code: Code) -> libcst.Call | None:
    """
    Return the call that is made of a function which is passed on, with the arguments it is known to be given.

    They are those of ``partial``, which count wherever its result goes, and of what is known to call it at once, in a
    thread or later. None when there are none, but for a method that is called so: it is given its object.
    """
    scope = symbols.scope_named(reference.holder, reference.module, reference.span)
    node, call = reference.node, reference.call
    args: list[libcst.Arg] = []
    given: list[libcst.Arg] | None = None
    while call is not None and argument(call, 0) is node and symbols.resolve(call.func, scope) == names.PARTIAL:
        args += [arg for arg in call.args if arg.value is not node]
        node, call = call, code.receivers.get(call)
    if call is not None:
        given = _given_by(call, node, symbols.resolve(call.func, scope) or "")
    # The arguments that ``partial`` has come before those that it is called with, but for the named ones.
    args = sorted((*args, *(given or ())), key=lambda arg: arg.keyword is not None or arg.star == "**")
    has_object = (
        given is not None
        and isinstance(reference.node, libcst.Attribute)
        and symbols.functions[reference.function].scope.receiver == "instance"
        and not symbols.reads_class(reference.node.value, scope)
    )
    return libcst.Call(reference.node, args) if args or has_object else None


def _given_by(  # noqa: PLR0911
    call: libcst.Call, function: libcst.BaseExpression, name: str
) -> list[libcst.Arg] | None:
    """
    Return the arguments with which ``call``, of what is called ``name``, calls the ``function`` it is given.

    None when it is not known to call it.
    """
    method = call.func.attr.value if isinstance(call.func, libcst.Attribute) else ""
    positional = [arg for arg in call.args if arg.keyword is None]
    place = next((place for place, arg in enumerate(positional) if arg.value is function), None)
    key = next((arg.keyword.value for arg in call.args if arg.keyword is not None and arg.value is function), None)
    others = [arg.value for arg in positional if arg.value is not function and not arg.star]
    if name in names.STARTED_THREADS:
        return _in_thread(call, names.STARTED_THREADS[name])
    if key == "key" and name in names.KEY_CALLERS:
        return [libcst.Arg(any_item(other)) for other in others[:1]]
    if key == "key" and method == "sort" and isinstance(call.func, libcst.Attribute):
        return [libcst.Arg(any_item(call.func.value))]
    if place is None:
        return None
    if names.PASSED_ITEMS.get(name) == place or (method == "map" and place == 0 and not name.startswith("builtins.")):
        return [libcst.Arg(any_item(other)) for other in others]
    if name == names.PASSED_UNPACKED:
        return [libcst.Arg(any_item(other), star="*") for other in others]
    if names.PASSED_ARGUMENTS.get(method) == place or (name in CALL_FUNCTIONS and place == 0):
        given = [arg for arg in call.args if arg not in positional[: place + 1]]
        return [arg for arg in given if name not in CALL_FUNCTIONS or arguments.keyword_of(arg) not in FOR_THE_LOOP]
    return None


def _in_thread(call: libcst.Call, place: int) -> list[libcst.Arg]:
    """Return the arguments that ``Thread`` or ``Timer`` calls its function with."""
    args = argument(call, place + 1 if place else None, "args")
    kwargs = argument(call, place + 2, "kwargs")
    found = [libcst.Arg(args, star="*")] if args is not None else []
    return [*found, *([libcst.Arg(kwargs, star="**")] if kwargs is not None else [])]


def with_first(call: libcst.Call, *given: libcst.BaseExpression) -> libcst.Call:
    """Return a call of what is not named there, with something ``given`` before its arguments."""
    return libcst.Call(ANY, [*map(libcst.Arg, given), *call.args])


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
