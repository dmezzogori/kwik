"""
What functions do with an async session, engine or connection that only a call shows them to have.

``def load(db): return db.scalar(1)`` says nothing of ``db``. When a call in async code passes a session, the method is
a coroutine there; other callers may pass something else, so the call is reported and not awaited. A function is read
once for each kind of values that calls pass to it, also through other functions, variables and attributes of objects.
"""

from __future__ import annotations

from dataclasses import astuple, dataclass, replace
from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.inference import argument
from kwik_migrate.convert.resolve import CONVERTED_OWNERS, Unresolved, resolve_call
from kwik_migrate.convert.uses import CallSite, call_in_thread
from kwik_migrate.convert.values import ASYNC, PLAIN, State

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator
    from collections.abc import Set as AbstractSet

    from kwik_migrate.convert.calls import CallGraph
    from kwik_migrate.convert.origins import Given
    from kwik_migrate.convert.scopes import RawFunction, Scope
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.convert.symbols import FunctionInfo, SymbolIndex
    from kwik_migrate.convert.uses import Uses
    from kwik_migrate.convert.values import Value

ENTERED = (names.SESSION, names.CONNECTION)
MAX_READINGS = 32
"""How many kinds of values a function is read for."""


@dataclass(frozen=True, eq=False)
class UntypedUse:
    """A method of an async object that is called, or an async object that ``with`` enters, where no type shows it."""

    site: CallSite
    code: Site[libcst.BaseExpression]
    target: str


def awaitable_name(method: str, kind: str | None, symbols: SymbolIndex, *, is_entered: bool) -> str | None:
    """
    Return the name of a method that is awaited, or entered with ``async with``, on an object of ``kind``.

    Without a known kind, it may be that of a session, an engine or a connection.
    """
    owner = CONVERTED_OWNERS.get(kind or "")
    for candidate in CONVERTED_OWNERS.values() if owner is None else (owner,):
        known = symbols.manifest.session_methods.get((candidate, method))
        if known is not None and (known.context_manager if is_entered else known.awaitable):
            return f"{candidate}.{method}" if owner is not None else method
    return None


def given_to_wrapper(wrapper: RawFunction, calls: Iterable[libcst.Call], function: FunctionInfo) -> Given:
    """Return the parameters of a wrapper that it passes on, in ``calls``, as the async objects of ``function``."""
    own = {param.name.value for _, param in wrapper.parameters}
    found: dict[str, Value] = {}
    for call in calls:
        for position, parameter in enumerate(function.parameters):
            passed = argument(call, None if parameter.kind == "keyword_only" else position, parameter.name)
            if parameter.annotation in CONVERTED_OWNERS and isinstance(passed, libcst.Name) and passed.value in own:
                found[passed.value] = ASYNC.of_kind(parameter.annotation)
    return tuple(sorted(found.items()))


class UntypedReader:
    """Follows the async objects that calls pass."""

    def __init__(self, symbols: SymbolIndex, graph: CallGraph, uses: Uses, rewritten: AbstractSet[CallSite]) -> None:
        """Follow the calls of ``graph``; an object is async when the factories it comes from are ``rewritten``."""
        self._symbols = symbols
        self._rewritten = rewritten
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
        self._entered: dict[Scope, list[Site[libcst.BaseExpression]]] = {}
        for item in graph.code.entered:
            self._entered.setdefault(item.scope, []).append(item)
        self._known = {(use.code.node, use.form) for use in uses.uses}
        self._settled = graph.code.awaited
        self._factories = {factory.code.node: site for site, factory in uses.factories.items() if site not in rewritten}
        self.stale: set[CallSite] = set()
        """The factories that are not rewritten and make something of an async object, among those in what is read."""

    def read(self, starts: Iterable[Scope], given: Iterable[tuple[RawFunction, Given]] = ()) -> list[UntypedUse]:
        """
        Return what is reached from the calls in the functions ``starts``, which have async objects.

        ``given`` has functions with async objects that no call in sight gives them.
        """
        found: dict[tuple[CallSite, str], UntypedUse] = {}
        read: dict[RawFunction, set[Given]] = {}
        pending = [*given, *(passed for scope in starts for passed in self._passed(scope, ()))]
        while pending:
            function, values = pending.pop()
            readings = read.setdefault(function, set())
            if values in readings or len(readings) == MAX_READINGS:
                continue
            readings.add(values)
            for use in self._uses_in(function.scope, values):
                found.setdefault((use.site, use.target), use)
            pending += self._passed(function.scope, values)
        return [found[key] for key in sorted(found)]

    def _passed(self, scope: Scope, given: Given) -> Iterator[tuple[RawFunction, Given]]:
        """Yield the functions that the code of a function gives async objects to, with what they are given."""
        for read, name in self._reads.get(scope, ()):
            holder = self._bare(self._symbols.origins.value_for(read.node.value, scope, given))
            for function in self._symbols.definitions_of(name, rebound=True) if holder != PLAIN else ():
                if function.scope.self_name is not None:
                    yield function, ((function.scope.self_name, holder),)
        for site in self._calls.get(scope, ()):
            callees = self._callees.get(site.node, ())
            call = call_in_thread(site.node, scope, self._symbols) or site.node
            # The object may be of a class that overrides the method, and a decorator may have a wrapper in its place.
            behind = [name for one in callees for name in (one, *self._overrides.get(one, ()))]
            for callee in dict.fromkeys(name for one in behind for name in (one, *self._wrappers.get(one, ()))):
                for function in self._symbols.definitions_of(callee, rebound=True):
                    values = self._symbols.origins.passed(function, call, scope, given)
                    bare = ((name, self._bare(value)) for name, value in values)
                    kept = tuple((name, value) for name, value in bare if value != PLAIN)
                    # A function in this one sees its variables, whatever it is given.
                    if kept or function.enclosing is scope:
                        yield function, kept

    def _bare(self, value: Value) -> Value:
        """Return a value without the factories it comes from, and as a plain one when nothing in it is async."""
        if value.state == State.ASYNC:
            is_async = self._uses.sites_of(value) <= self._rewritten
            return replace(value, conditions=frozenset(), cls=None, given=None) if is_async else PLAIN
        inner = tuple((name, self._bare(item)) for name, item in value.given or ())
        if all(item == PLAIN for _, item in inner):
            return PLAIN
        return replace(value, conditions=frozenset(), given=inner)

    def _uses_in(self, scope: Scope, given: Given) -> Iterator[UntypedUse]:  # noqa: C901
        for site in self._calls.get(scope, ()):
            # A call of a factory is replaced, so what kwik does in its own is of no matter.
            if site.node in self._factories and scope.name not in names.FACTORY_RESULTS:
                values = (self._symbols.origins.value_for(arg.value, scope, given) for arg in site.node.args)
                if any(self._bare(value).state == State.ASYNC for value in values):
                    self.stale.add(self._factories[site.node])
            func = site.node.func
            if not isinstance(func, libcst.Attribute) or (site.node, "await") in self._known:
                continue
            if (site.node, "enter") in self._known or site.node in self._settled:
                continue
            holder = self._symbols.origins.value_for(func.value, scope, given)
            is_entered = any(item.node is site.node for item in self._entered.get(scope, ()))
            if holder.state == State.ASYNC and self._is_unproven(site):
                target = awaitable_name(func.attr.value, holder.kind, self._symbols, is_entered=is_entered)
                if target is not None:
                    yield UntypedUse(self._at(site), site, target)
        for item in self._entered.get(scope, ()):
            if (item.node, "enter") in self._known or item.node in self._settled or isinstance(item.node, libcst.Call):
                continue
            value = self._symbols.origins.value_for(item.node, scope, given)
            if value.state == State.ASYNC and value.kind in ENTERED:
                yield UntypedUse(self._at(item), item, (value.kind or "").rpartition(".")[2])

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
