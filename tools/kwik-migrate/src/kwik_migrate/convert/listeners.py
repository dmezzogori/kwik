"""
The listeners for the end of a transaction on an async session, which has no events.

For one of ``after_commit``, the special rewrites say to call ``kwik.database.after_commit`` in its place, which also
runs a coroutine function. So the reports say nothing of what such a listener does not await, nor of what blocks in it,
unless it listens to something else as well, or code of the application calls it directly too.
"""

from __future__ import annotations

from dataclasses import astuple, dataclass
from functools import cached_property
from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.contexts import EVENT_HANDLER, consumer_of
from kwik_migrate.convert.inference import argument
from kwik_migrate.convert.uses import CallSite

if TYPE_CHECKING:
    from kwik_migrate.convert.analysis import Analysis
    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.convert.symbols import ClassInfo, FunctionInfo

COMMIT = frozenset({"after_commit"})


@dataclass(frozen=True)
class Replaced:
    """The listeners that ``kwik.database.after_commit`` takes the place of."""

    calls: frozenset[libcst.CSTNode] = frozenset()
    """The calls that add them."""
    lambdas: frozenset[libcst.CSTNode | None] = frozenset()
    functions: frozenset[str] = frozenset()

    def has(self, site: Site[libcst.BaseExpression]) -> bool:
        """Tell whether some code is in one of them."""
        return site.caller in self.functions or not self.lambdas.isdisjoint(site.within)


class Listeners:
    """Finds these listeners in an analysed project."""

    def __init__(self, analysis: Analysis) -> None:
        """Read the calls of the project."""
        self._analysis, self._flow = analysis, analysis.transactions.flow
        self._symbols, self._graph = analysis.facts.symbols, analysis.facts.graph

    def class_of(self, target: libcst.BaseExpression, scope: Scope) -> str | None:
        """Return which async class the target of a listener is certain to be of, whoever calls the code around it."""
        span = self._symbols.span_of(scope.module, target)
        return self._analysis.listener_targets.get(CallSite(scope.module, *astuple(span)))

    def events_of(self, call: libcst.Call, scope: Scope) -> frozenset[str]:
        """Return the events that a call of a function for listeners may name."""
        named = argument(call, 1, "identifier")
        behind = [] if named is None else self._flow.behind((named, scope))
        return frozenset(str(node.evaluated_value) for node, _ in behind if isinstance(node, libcst.SimpleString))

    def ends(self, call: libcst.Call, owner: FunctionInfo | ClassInfo | None, scope: Scope) -> frozenset[str]:
        """Return those that are for the end of a transaction, when the target is an async session or its factory."""
        target, events = argument(call, 0, "target"), self.events_of(call, scope) & names.AFTER_COMMIT_EVENTS
        if target is None or not events:
            return frozenset()
        is_session = self.class_of(target, scope) == "AsyncSession"
        return events if is_session or self._analysis.is_async_factory(target, owner, scope) else frozenset()

    @cached_property
    def replaced(self) -> Replaced:
        """
        The listeners of a commit, without the functions that are given to another event too, or called directly.

        What only their code calls goes where they go.
        """
        symbols, code = self._symbols, self._graph.code
        adding = {names.EVENT_LISTEN, names.EVENT_DECORATOR}
        calls = frozenset(
            site.node
            for site in code.calls
            if symbols.resolve(site.node.func, site.scope) in adding
            and self.ends(site.node, site.owner, site.scope) == COMMIT
        )
        if not calls:
            return Replaced()
        added: dict[str, set[libcst.CSTNode | None]] = {}
        for reference in self._graph.references:
            if consumer_of(reference, symbols) == EVENT_HANDLER:
                added.setdefault(reference.function, set()).add(reference.receiver)
        for name, given in self._analysis.facts.listening.items():
            added.setdefault(name, set()).update(given)
        for site, info in code.decorators:
            node = site.node
            if isinstance(node, libcst.Call) and symbols.resolve(node.func, site.scope) == names.EVENT_DECORATOR:
                added.setdefault(info.name, set()).add(node)
        functions = {name for name, by in added.items() if by <= calls}
        tests = self._analysis.facts.test_modules
        called = {
            edge.callee for edge in self._graph.edges if edge.module not in tests and edge.caller not in functions
        }
        lambdas = frozenset(argument(call, 2, "fn") for call in calls if isinstance(call, libcst.Call))
        functions -= called
        callers: dict[str, set[str]] = {}
        for edge in self._graph.edges:
            callers.setdefault(edge.callee, set()).add(edge.caller)
        for name in self._analysis.facts.open:
            callers.setdefault(name, set()).add("")  # it may be called from anywhere
        while more := {name for name, by in callers.items() if name not in functions and by <= functions}:
            functions |= more
        return Replaced(calls, lambdas - {None}, frozenset(functions))
