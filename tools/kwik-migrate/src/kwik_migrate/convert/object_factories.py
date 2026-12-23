"""
What a method uses of its object, and which factories of kwik stay sync, for what a thread runs through a wrapper.

An object may have an async session factory and a sync one, and ``pool.submit(safely, reports.build)`` needs only that
of ``build``. A sync one of kwik looks as one that becomes async: whether it does depends on the code in the event loop.
"""

from __future__ import annotations

from functools import cached_property
from typing import TYPE_CHECKING, cast

import libcst
import libcst.matchers as m

from kwik_migrate.convert import names
from kwik_migrate.convert.contexts import is_run_in_thread
from kwik_migrate.convert.uses import CallSite, inside
from kwik_migrate.convert.values import Handed

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Mapping, Sequence
    from collections.abc import Set as AbstractSet

    from kwik_migrate.convert.calls import CallGraph
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.convert.symbols import SymbolIndex
    from kwik_migrate.convert.uses import Uses
    from kwik_migrate.convert.values import Value


class ObjectFactories:
    """Tells what methods use of their objects, by the names in their code."""

    def __init__(self, symbols: SymbolIndex, graph: CallGraph, uses: Uses, starts: Iterable[str]) -> None:
        """Read the code of ``graph``, of which the event loop runs what the functions ``starts`` lead to."""
        self._symbols, self._graph, self._uses, self._starts = symbols, graph, uses, starts

    def used_by(self, method: str, value: Value) -> list[Value]:
        """
        Return the sessions, engines and factories in an object that the code of its ``method`` has a name of.

        Of an object that comes from elsewhere, as ``self`` does, they are those of all of its class that are made in
        sight, unless something else may make one too.
        """
        origins = self._symbols.origins
        values = [value] if value.given is not None else self._made(value, method)
        parts = [part for one in values for part in origins.sessions_in(one)]
        read = (
            self._names_read(method, {one.cls for each in values for one in inside(each) if one.cls})
            if parts
            else set()
        )
        # The items of a container have no name, and what gets a context reads its session.
        return [
            part
            for path, part in parts
            if all(step in read or step == names.CONTEXT_SESSION or not step.isidentifier() for step in path)
        ]

    def _made(self, value: Value, method: str) -> list[Value]:
        """Return what the object of a method may be, when nothing there shows how it was made."""
        family = self._symbols.family(value.cls or self._symbols.functions[method].class_name or "")
        calls = [site for cls in family for site in self._constructions.get(cls, ())]
        is_closed = self._given_away.isdisjoint(family)
        return [self._symbols.origins.value(site.node, site.scope) for site in calls if is_closed] or [value]

    @cached_property
    def _constructions(self) -> Mapping[str, Sequence[Site[libcst.Call]]]:
        """The calls of each class of the project, but for those in the tests."""
        found: dict[str, list[Site[libcst.Call]]] = {}
        for site in self._graph.code.calls:
            cls = self._symbols.resolve(site.node.func, site.scope) or ""
            if cls in self._symbols.classes and site.scope.module not in self._symbols.test_modules:
                found.setdefault(cls, []).append(site)
        return found

    @cached_property
    def _given_away(self) -> AbstractSet[str | None]:
        """What calls get by its name, as a class that a library makes objects of."""
        return {self._symbols.resolve(arg.value, one.scope) for one in self._graph.code.calls for arg in one.node.args}

    def _names_read(self, method: str, classes: Collection[str]) -> AbstractSet[str]:
        """Return the attributes that a method names, and what it calls, which may be a method of one of ``classes``."""
        found, seen, pending = set[str](), set[str | None](), [method]
        while pending:
            name = pending.pop()
            if name in seen or name not in self._symbols.functions:
                continue
            seen.add(name)
            named = {*m.findall(self._symbols.functions[name].node.body, m.Attribute())} - self._given_to_threads
            new = {cast("libcst.Attribute", node).attr.value for node in named}
            found |= new
            pending += self._called.get(name, ())
            pending += [self._symbols.find_method(cls, one) or "" for cls in classes for one in new]
        return found

    @cached_property
    def _given_to_threads(self) -> AbstractSet[libcst.CSTNode]:
        """The functions that a started thread or an executor gets, where the source names them."""
        return {one.node for one in self._graph.references if is_run_in_thread(one, self._symbols)}

    @cached_property
    def _called(self) -> Mapping[str, Sequence[str]]:
        """What each function calls or gives away, but for what a thread that it starts runs."""
        found: dict[str, list[str]] = {}
        for edge in self._graph.edges:
            if edge.kind != "thread":  # what a thread runs has a reference as well
                found.setdefault(edge.caller, []).append(edge.callee)
        for reference in self._graph.references:
            if reference.node not in self._given_to_threads:
                found.setdefault(reference.holder, []).append(reference.function)
        for table in (self._graph.overrides, self._graph.wrappers):
            for name, others in table.items():
                found.setdefault(name, []).extend(others)
        return found

    def stays_sync(self, value: Value) -> bool:
        """Tell whether something is of an engine that kwik makes, which nothing in the event loop uses."""
        made = {names.FACTORY_RESULTS.get(getattr(need, "factory", "")) for need in value.conditions}
        is_made = names.ENGINE in made and not any(isinstance(need, Handed) for need in value.conditions)
        return is_made and self._uses.sites_of(value).isdisjoint(self._used_in_loop)

    @cached_property
    def _used_in_loop(self) -> AbstractSet[CallSite]:
        """The factories of which code in the event loop uses something, without what it only gives to a thread."""
        reached, pending, found = set[str](), [*self._starts], set[CallSite]()
        while pending:
            name = pending.pop()
            pending += () if name in reached else self._called.get(name, ())
            reached.add(name)
        value = self._symbols.origins.value
        for use in self._uses.uses:
            call, scope = use.code.node, use.code.scope
            if use.holder not in reached or use.target.endswith(".__init__"):
                continue  # what a constructor keeps is used by the methods
            is_method = isinstance(call, libcst.Call) and isinstance(call.func, libcst.Attribute)
            if use.passes and is_method and use.target in self._symbols.functions:
                parts = [value(arg.value, scope) for arg in call.args]
                parts += self.used_by(use.target, value(call.func.value, scope))
                found.update(*map(self._uses.sites_of, parts))
            else:
                found |= use.needs | use.passes
        return found
