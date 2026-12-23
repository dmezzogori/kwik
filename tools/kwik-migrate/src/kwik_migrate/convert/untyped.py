"""
What functions do with an async session, engine or connection that only a call shows them to have.

``def load(db): return db.scalar(1)`` says nothing of ``db``. When a call in async code passes a session, the method is
a coroutine there; other callers may pass something else, so the call is reported and not awaited. A function is read
once for each kind of values that calls pass to it, also through other functions, variables, attributes of objects and
items of containers. What a function is given where it is passed on to something that calls it counts as well.
"""

from __future__ import annotations

from dataclasses import astuple, dataclass, replace
from functools import cached_property
from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.inference import argument, is_none
from kwik_migrate.convert.resolve import CONVERTED_OWNERS, Unresolved, method_of, resolve_call
from kwik_migrate.convert.sync_objects import SyncNeed, listened, sync_need
from kwik_migrate.convert.uses import CallSite, call_in_thread, handed_to, is_mixed
from kwik_migrate.convert.values import ANYTHING, ASYNC, LITERAL_NONE, PLAIN, UNPROVEN, Handed, State, pack
from kwik_migrate.convert.values import Site as FactorySite

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Iterator, Mapping
    from collections.abc import Set as AbstractSet

    from kwik_migrate.convert.calls import CallGraph
    from kwik_migrate.convert.origins import Given
    from kwik_migrate.convert.scopes import RawFunction, Scope
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.convert.symbols import FunctionInfo, SymbolIndex
    from kwik_migrate.convert.uses import Uses
    from kwik_migrate.convert.values import Value

ENTERED = (names.SESSION, names.CONNECTION)
BY_PLACE = frozenset({"positional_only", "positional"})
"""The kinds of parameters that an unpacked argument fills."""
MAX_READINGS = 32
"""How many kinds of values a function is read for."""
MAX_ROUNDS = 5
"""How many times what functions give each other is followed around a circle of calls."""


@dataclass(frozen=True, eq=False)
class UntypedUse:
    """
    A method of an async object that is called, or an async object that ``with`` enters, where no type shows it.

    With ``is_mixed``, one source of the object is certainly sync, and others become async. ``need`` says what a call
    of a library needs a sync object for, when it is one that gets the async one, and ``listened`` is the object that a
    listener is put on.
    """

    site: CallSite
    code: Site[libcst.BaseExpression]
    target: str
    is_mixed: bool
    need: SyncNeed | None = None
    listened: libcst.BaseExpression | None = None


def awaitable_name(method: str, kind: str | None, symbols: SymbolIndex, *, is_entered: bool) -> str | None:
    """
    Return the name of a method that is awaited, or entered with ``async with``, on an object of ``kind``.

    Without a known kind, it may be that of a session, an engine or a connection, unless it may be ``ANYTHING``.
    """
    if kind == ANYTHING:
        return None
    owner = CONVERTED_OWNERS.get(kind or "")
    for candidate in CONVERTED_OWNERS.values() if owner is None else (owner,):
        known = method_of(candidate, method, symbols.manifest)
        if known is not None and (known.context_manager if is_entered else known.awaitable):
            return f"{candidate}.{method}" if owner is not None else method
    return None


def given_to_wrapper(
    wrapper: RawFunction, calls: Iterable[libcst.Call], function: FunctionInfo, symbols: SymbolIndex
) -> Given:
    """
    Return the parameters of a wrapper that it passes on, in ``calls``, as the async objects of ``function``.

    They are its sessions, engines and connections, and the objects that have one, as ``self`` may.
    """
    own = {param.name.value for _, param in wrapper.parameters}
    values = [_declared(function, position, symbols) for position in range(len(function.parameters))]
    found: dict[str, Value] = {}
    for call in calls:
        for position, parameter in enumerate(function.parameters):
            passed = argument(call, None if parameter.kind == "keyword_only" else position, parameter.name)
            if values[position] != PLAIN and isinstance(passed, libcst.Name) and passed.value in own:
                found[passed.value] = values[position]
        for position, arg in enumerate(call.args):
            if arg.star == "*" and isinstance(arg.value, libcst.Name) and arg.value.value in own:
                given = [value for value, one in zip(values, function.parameters, strict=True) if one.kind in BY_PLACE]
                if any(value != PLAIN for value in given[position:]):
                    found[arg.value.value] = pack(given[position:])
                break
    return tuple(sorted(found.items()))


def _declared(function: FunctionInfo, position: int, symbols: SymbolIndex) -> Value:
    """Return what the definition of a function says of a parameter: an async object, one that has some, or neither."""
    parameter = function.parameters[position]
    if parameter.annotation in CONVERTED_OWNERS:
        return ASYNC.of_kind(parameter.annotation)
    is_self = position == 0 and function.scope.self_name is not None and function.scope.receiver == "instance"
    cls = function.class_name if is_self else parameter.type
    return symbols.origins.object_of(cls) if cls is not None and symbols.origins.may_have_session(cls) else PLAIN


def _left_out(call: libcst.Call, function: RawFunction) -> set[str]:
    """Return the parameters of a function to which a call certainly leaves their default, None."""
    if any(arg.star for arg in call.args):
        return set()
    named = {arg.keyword.value for arg in call.args if arg.keyword is not None}
    others = function.parameters[len(call.args) - len(named) + (function.scope.self_name is not None) :]
    return {param.name.value for _, param in others if param.default is not None and is_none(param.default)} - named


class UntypedReader:
    """Follows the async objects that calls pass."""

    def __init__(  # noqa: PLR0913
        self,
        symbols: SymbolIndex,
        graph: CallGraph,
        uses: Uses,
        rewritten: AbstractSet[CallSite],
        pinned: AbstractSet[str],
        *,
        reported: AbstractSet[CallSite] = frozenset(),
        handlers: Iterable[str] = (),
    ) -> None:
        """
        Follow the calls of ``graph``.

        An object is async when the factories it comes from are ``rewritten``, unless a closure of a ``pinned``
        function takes it from there. The call of a session factory is none that is rewritten: what it gives is async
        when the session factory is. The calls that are ``reported`` have a finding, which covers what is done with it.
        SQLAlchemy calls the event ``handlers``: one that is defined in a function sees the variables of it.
        """
        self._symbols = symbols
        self._rewritten = rewritten
        self._reported = reported
        self._pinned = pinned
        self._uses = uses
        self._overrides = graph.overrides
        self._wrappers = graph.wrappers
        self._callees: dict[libcst.CSTNode, list[str]] = {}
        for edge in graph.edges:
            if edge.kind in {"call", "unproven", "thread"}:
                self._callees.setdefault(edge.node, []).append(edge.callee)
        properties = {edge.node: edge.callee for edge in graph.edges if edge.kind == "implicit"}
        self._reads: dict[Scope, list[tuple[Site[libcst.Attribute], str]]] = {}
        for read in graph.code.reads:
            if read.node in properties:
                self._reads.setdefault(read.scope, []).append((read, properties[read.node]))
        self._calls: dict[Scope, list[Site[libcst.Call]]] = {}
        for site in graph.code.calls:
            if not site.is_quoted:
                self._calls.setdefault(site.scope, []).append(site)
        self._handed: dict[Scope, list[Site[libcst.Call]]] = {}
        handed = {call.reference for call in uses.handed}
        for call in uses.handed:
            self._handed.setdefault(call.site.scope, []).append(call.site)
            self._callees[call.site.node] = [call.edge.callee]
        self._entered: dict[Scope, list[Site[libcst.BaseExpression]]] = {}
        for item in graph.code.entered:
            self._entered.setdefault(item.scope, []).append(item)
        self._known = {(use.code.node, use.form) for use in (*uses.uses, *uses.listeners)}
        self._named = {reference.function for reference in graph.references if reference not in handed}
        self._settled = graph.code.awaited
        self._code = graph.code
        self._needs: dict[libcst.Call, SyncNeed | None] = {}
        self._handlers = tuple(handlers)
        self._factories = {factory.code.node: site for site, factory in uses.factories.items() if site not in rewritten}
        self.stale: set[CallSite] = set()
        """The factories that are not rewritten and make something of an async object, among those in what is read."""

    def read(self, starts: Iterable[Scope], given: Iterable[tuple[RawFunction, Given]] = ()) -> list[UntypedUse]:
        """
        Return what is reached from the calls in the functions ``starts``, which have async objects.

        ``given`` has functions with async objects that no call in sight gives them.
        """
        found: dict[tuple[CallSite, str, bool], UntypedUse] = {}
        read: dict[RawFunction, set[Given]] = {}
        pending = [*given, *(reached for scope in starts for reached in self._reached_from(scope, ()))]
        while pending:
            function, values = pending.pop()
            readings = read.setdefault(function, set())
            if values in readings or len(readings) == MAX_READINGS:
                continue
            readings.add(values)
            for use in self._uses_in(function.scope, values):
                found.setdefault((use.site, use.target, not use.is_mixed), use)
            pending += self._reached_from(function.scope, values)
        return [found[key] for key in sorted(found)]

    @cached_property
    def _handlers_in(self) -> dict[Scope, list[RawFunction]]:
        """The event handlers that are defined in a function, by the scope of that."""
        found: dict[Scope, list[RawFunction]] = {}
        for function in (one for name in self._handlers for one in self._symbols.definitions_of(name, rebound=True)):
            if function.enclosing.kind == "function":
                found.setdefault(function.enclosing, []).append(function)
        return found

    def _reached_from(self, scope: Scope, given: Given) -> Iterator[tuple[RawFunction, Given]]:
        """Yield the functions that code gives async objects to, and the event handlers that see its variables."""
        yield from ((function, values) for _, function, values in self._passed(scope, given))
        for handler in self._handlers_in.get(scope, ()):
            seen = [name for name in scope.bindings if name not in handler.scope.bindings]
            values = ((name, self._value(libcst.Name(name), scope, given)) for name in seen)
            yield handler, tuple((name, value) for name, value in values if value != PLAIN)

    def _passed(
        self, scope: Scope, given: Given, *, only: AbstractSet[libcst.CSTNode] | None = None
    ) -> Iterator[tuple[Site[libcst.CSTNode], RawFunction, Given]]:
        """
        Yield the functions that the code of a function gives async objects to, where, and what they are given.

        With ``only``, no other calls are read.
        """
        for read, name in self._reads.get(scope, ()):
            holder = self._bare(self._symbols.origins.value_for(read.node.value, scope, given), scope)
            for function in self._symbols.definitions_of(name, rebound=True) if holder != PLAIN else ():
                if function.scope.self_name is not None:
                    yield read, function, ((function.scope.self_name, holder),)
        for site in (*self._calls.get(scope, ()), *self._handed.get(scope, ())):
            if only is not None and site.node not in only:
                continue
            yield from ((site, *handler) for handler in self._handler_of(site.node, scope, given))
            call = call_in_thread(site.node, scope, self._symbols) or site.node
            for function, passing in self._run_by(call, self._callees.get(site.node, ())):
                values = self._symbols.origins.passed(function, passing, scope, given)
                bare = ((name, self._bare(value, scope)) for name, value in values)
                kept = tuple((name, value) for name, value in bare if value != PLAIN)
                # A function in this one sees its variables, whatever it is given.
                if kept or function.enclosing is scope:
                    yield site, function, kept

    def _handler_of(self, call: libcst.Call, scope: Scope, given: Given) -> Iterator[tuple[RawFunction, Given]]:
        """Yield the method ``x.write`` in ``event.listen(target, "...", x.write)``, with ``x`` as its object."""
        is_listener = self._symbols.resolve(call.func, scope) == names.EVENT_LISTEN
        handler = argument(call, 2, "fn") if is_listener else None
        if isinstance(handler, libcst.Attribute):
            holder = self._bare(self._symbols.origins.value_for(handler.value, scope, given), scope)
            for function in self._symbols.definitions_behind(handler, scope) if holder != PLAIN else ():
                if function.scope.self_name is not None:
                    yield function, ((function.scope.self_name, holder),)

    def _run_by(self, call: libcst.Call, callees: Iterable[str]) -> Iterator[tuple[RawFunction, libcst.Call]]:
        """
        Yield the functions that a call may run, each with the call as that function gets it.

        The object may be of a class that overrides the method, and a decorator may have a wrapper in its place, which
        gets the object as its first argument.
        """
        for name in dict.fromkeys(name for one in callees for name in (one, *self._overrides.get(one, ()))):
            for function in self._symbols.definitions_of(name, rebound=True):
                yield function, call
            info = self._symbols.functions[name]
            is_method = info.scope.receiver == "instance" and isinstance(call.func, libcst.Attribute)
            first = [libcst.Arg(call.func.value)] if is_method and isinstance(call.func, libcst.Attribute) else []
            for wrapper in self._wrappers.get(name, ()):
                for function in self._symbols.definitions_of(wrapper, rebound=True):
                    yield function, call.with_changes(args=[*first, *call.args]) if first else call

    def _bare(self, value: Value, scope: Scope) -> Value:
        """
        Return a value without the factories it comes from, and as a plain one when nothing in it is async.

        One that may be a sync object keeps saying so.
        """
        if value.state == State.ASYNC or is_mixed(value):
            made = frozenset(
                need
                for need in value.conditions
                if isinstance(need, FactorySite) and need.factory == names.SESSIONMAKER
            )
            settled = self._uses.sites_of(replace(value, conditions=made)) - self._reported
            sites = self._uses.sites_of(value) - settled
            is_async = bool(sites) or handed_to(value, scope.name).isdisjoint(self._pinned)
            found = replace(value, conditions=frozenset(), cls=None, given=None, item=None)
            return found if is_async and sites <= self._rewritten else PLAIN
        if value.given is None and value.cls is not None and self._symbols.origins.may_have_session(value.cls):
            return self._symbols.origins.object_of(value.cls)
        inner = tuple((name, self._bare(item, scope)) for name, item in value.given or ())
        item = None if value.item is None else self._bare(value.item, scope)
        if all(one == PLAIN for _, one in inner) and item in {None, PLAIN}:
            return PLAIN
        return replace(value, conditions=frozenset(), given=inner or None, item=item)

    def _uses_in(self, scope: Scope, given: Given) -> Iterator[UntypedUse]:  # noqa: C901, PLR0912
        for site in self._calls.get(scope, ()):
            # A call of a factory is replaced, so what kwik does in its own is of no matter.
            if site.node in self._factories and scope.name not in names.FACTORY_RESULTS:
                values = (self._symbols.origins.value_for(arg.value, scope, given) for arg in site.node.args)
                if any(self._bare(value, scope).state == State.ASYNC for value in values):
                    self.stale.add(self._factories[site.node])
            func = site.node.func
            if (site.node, "await") in self._known:
                continue
            yield from self._needs_in(site, scope, given)
            if not isinstance(func, libcst.Attribute):
                continue
            if (site.node, "enter") in self._known or site.node in self._settled:
                continue
            holder = self._value(func.value, scope, given)
            is_entered = any(item.node is site.node for item in self._entered.get(scope, ()))
            if (holder.state == State.ASYNC or is_mixed(holder)) and self._is_unproven(site):
                target = awaitable_name(func.attr.value, holder.kind, self._symbols, is_entered=is_entered)
                if target is None and site.node in self._code.statements:  # a transaction that is begun and dropped
                    target = awaitable_name(func.attr.value, holder.kind, self._symbols, is_entered=True)
                if target is not None:
                    yield UntypedUse(self._at(site), site, target, is_mixed(holder))
        for item in self._entered.get(scope, ()):
            if (item.node, "enter") in self._known or item.node in self._settled:
                continue
            is_call = isinstance(item.node, libcst.Call)
            if is_call and self._value(item.node.func, scope, given).kind != names.SESSIONMAKER:
                continue  # what a method gives is read with the calls, and a function may give a context manager
            value = self._value(item.node, scope, given)
            if (value.state == State.ASYNC or is_mixed(value)) and value.kind in ENTERED:
                target = (value.kind or "").rpartition(".")[2]
                yield UntypedUse(self._at(item), item, target, is_mixed(value))

    def _needs_in(self, site: Site[libcst.Call], scope: Scope, given: Given) -> Iterator[UntypedUse]:
        """Yield a call that needs a sync engine, connection or session, when it gets an async one."""
        if site.node not in self._needs:
            self._needs[site.node] = sync_need(site.node, scope, self._symbols)
        # A call of a factory is replaced, so what kwik does in its own is of no matter.
        need = None if scope.name in {**names.FACTORY_RESULTS, **names.SESSION_CONTEXTS} else self._needs[site.node]
        nodes = () if need is None else [node for node in need.given if not self._code.is_bound(node)]
        values = [self._value(node, scope, given) for node in nodes]
        found = [value for value in values if value.state == State.ASYNC or is_mixed(value)]
        if need is not None and found:
            yield UntypedUse(self._at(site), site, need.target, any(map(is_mixed, found)), need)
        target = listened(site.node, scope, self._symbols)
        value = PLAIN if target is None or self._code.is_bound(target) else self._value(target, scope, given)
        if value.state == State.ASYNC or is_mixed(value):
            cls = names.ASYNC_CLASSES.get(value.kind or "", "").rpartition(".")[2]
            yield UntypedUse(self._at(site), site, cls, is_mixed(value), listened=target)

    @cached_property
    def _callers(self) -> dict[RawFunction, list[tuple[Scope, libcst.Call]]]:
        """The calls in sight that may run each function, as it gets them, with the scope of their code."""
        found: dict[RawFunction, list[tuple[Scope, libcst.Call]]] = {}
        for scope, site in [
            (s, one) for table in (self._calls, self._handed) for s, sites in table.items() for one in sites
        ]:
            call = call_in_thread(site.node, scope, self._symbols) or site.node
            for function, passing in self._run_by(call, self._callees.get(site.node, ())):
                found.setdefault(function, []).append((scope, passing))
        return found

    def is_always_async(self, use: UntypedUse, starts: Collection[Scope], roots: Collection[str]) -> bool:
        """
        Tell whether the object of a listener is async whichever call in sight leads to the function around it.

        ``starts`` are the functions that run in the event loop, and other code calls the ``roots``.
        """
        function = self._symbols.raw_functions[use.code.scope]
        found = [
            value
            for given in (self._given_by_all(function, starts, roots) if use.listened is not None else ())
            if (value := self._symbols.origins.value_for(use.listened, function.scope, given)).state != State.NONE
        ]
        values = [self._bare(value, function.scope) for value in found]
        owners = {CONVERTED_OWNERS.get(value.kind or "") if value.state == State.ASYNC else None for value in values}
        return owners == {use.target}

    def _given_by_all(
        self, function: RawFunction, starts: Collection[Scope], roots: Collection[str]
    ) -> Collection[Given]:
        """
        Return what the calls in sight give a function, each kind of values once.

        Of functions that call each other in a circle, what one gives on is followed around it until nothing changes,
        or ``MAX_ROUNDS`` times, or till there are many kinds of values: there may be no end of what they make of it.
        """
        leading = [*self._leading_to(function, set())]
        found: dict[RawFunction, Collection[Given]] = dict.fromkeys(leading, ())
        # Those that only call each other are called by code that is not in sight.
        for outside in ((), ((),)):
            for one in leading:
                found[one] = found[one] or outside
            for _ in range(MAX_ROUNDS):
                before = dict(found)
                for one in leading:
                    found[one] = dict.fromkeys(self._given_by_calls(one, found, starts, roots))
                if found == before or sum(map(len, found.values())) > MAX_READINGS * len(leading):
                    break
            if all(found.values()):
                break
        return found[function]

    def _leading_to(self, function: RawFunction, seen: set[RawFunction]) -> Iterator[RawFunction]:
        """Yield the functions that lead to one, each after those that call it, and at last the function itself."""
        seen.add(function)
        for scope, _ in self._callers.get(function, ()):
            caller = self._symbols.raw_functions.get(scope)
            if caller is not None and caller not in seen:
                yield from self._leading_to(caller, seen)
        yield function

    def _given_by_calls(
        self,
        function: RawFunction,
        known: Mapping[RawFunction, Collection[Given]],
        starts: Collection[Scope],
        roots: Collection[str],
    ) -> Iterator[Given]:
        """Yield what each call of a function gives it, and nothing at all for one that is not in sight."""
        calls = self._callers.get(function, ())
        if not calls or function.name in self._named or function.name in roots:
            yield ()
        for scope, call in calls:
            caller = self._symbols.raw_functions.get(scope)
            left_out = _left_out(call, function)
            for given in [()] if caller is None else known[caller]:
                passed = self._symbols.origins.passed(function, call, scope, given)
                values = ((name, LITERAL_NONE if name in left_out else value) for name, value in passed)
                yield tuple(
                    (name, self._received(function, name, self._given_there(value, scope, starts)))
                    for name, value in values
                )

    def _received(self, function: RawFunction, name: str, value: Value) -> Value:
        """
        Return what a function gets for a parameter.

        Its annotation says the async class after a conversion, so it does not settle what a call leaves open.
        """
        is_open = value == PLAIN and self._value(libcst.Name(name), function.scope, ()) != PLAIN
        return UNPROVEN if is_open else value

    def _given_there(self, value: Value, scope: Scope, starts: Collection[Scope]) -> Value:
        """Return a value that some code passes on: what its callers give is not async outside the event loop."""
        if value.state == State.NONE:
            return value
        is_async = scope in starts or Handed(scope.name) not in value.conditions
        return self._bare(value, scope) if is_async else PLAIN

    def _value(self, node: libcst.BaseExpression, scope: Scope, given: Given) -> Value:
        return self._bare(self._symbols.origins.value_for(node, scope, given), scope)

    def _is_unproven(self, site: Site[libcst.Call]) -> bool:
        found = resolve_call(
            site.node,
            module=site.module,
            function=site.owner,
            symbols=self._symbols,
            manifest=self._symbols.manifest,
        )
        return isinstance(found, Unresolved)

    def _at(self, site: Site[libcst.BaseExpression]) -> CallSite:
        return CallSite(site.module, *astuple(self._symbols.span_of(site.module, site.node)))


class SyncReader(UntypedReader):
    """Follows the objects that calls pass and that are sync for certain, or have one that is, to factories of kwik."""

    def __init__(self, symbols: SymbolIndex, graph: CallGraph, uses: Uses) -> None:
        """Follow the calls of ``graph``."""
        super().__init__(symbols, graph, uses, frozenset(), frozenset())
        self._sync_calls = uses.sync_calls
        self._made: dict[Scope, list[tuple[CallSite, libcst.Call]]] = {}
        for site, factory in uses.factories.items():
            if isinstance(factory.code.node, libcst.Call):
                self._made.setdefault(factory.code.scope, []).append((site, factory.code.node))

    def given_sync(self, starts: Iterable[Scope]) -> dict[CallSite, list[Site[libcst.CSTNode]]]:
        """Return the factories that calls in ``starts`` give a sync object through other functions, with the calls."""
        found: dict[CallSite, list[Site[libcst.CSTNode]]] = {}
        for scope in starts:
            pending, seen = list(self._passed(scope, (), only=self._sync_calls)), set()
            for first, function, given in pending:  # it grows
                if (first, function, given) in seen or len(seen) == MAX_READINGS:
                    continue
                seen.add((first, function, given))
                for site, call in self._made.get(function.scope, ()):
                    values = [self._symbols.origins.value_for(arg.value, function.scope, given) for arg in call.args]
                    if any(value.state == State.SYNC for value in values):
                        found.setdefault(site, []).append(first)
                pending += [(first, *passed) for _, *passed in self._passed(function.scope, given)]
        return found

    def _bare(self, value: Value, scope: Scope) -> Value:  # noqa: ARG002
        """Return a value that is sync or has a sync object, and any other as a plain one."""
        return replace(value, conditions=frozenset()) if value.is_sync else PLAIN
