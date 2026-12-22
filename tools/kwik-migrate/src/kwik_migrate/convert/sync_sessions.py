"""
The sync sessions that async code makes by hand: they block the event loop, or raise on an async engine.

The special rewrites report each of them, and the report of session state then says nothing of its function.
"""

from __future__ import annotations

from dataclasses import astuple
from functools import cached_property
from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.findings import MIXED
from kwik_migrate.convert.fixpoint import nearest
from kwik_migrate.convert.inference import without_subscript
from kwik_migrate.convert.uses import CallSite
from kwik_migrate.convert.values import State

if TYPE_CHECKING:
    from collections.abc import Collection

    from kwik_migrate.convert.analysis import Analysis
    from kwik_migrate.convert.flow import Placed
    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.sites import Site

BEGIN = "begin"
"""A method of sessions, engines, connections and session factories."""


class SyncSessions:
    """Finds the calls that make a sync session in the event loop, but not in tests."""

    def __init__(self, analysis: Analysis) -> None:
        """Read the calls of an analysed project."""
        self._analysis, self._facts = analysis, analysis.facts
        self._symbols, self._code = analysis.facts.symbols, analysis.facts.graph.code
        self._flow = analysis.transactions.flow

    def find(self) -> dict[libcst.Call, bool]:
        """Return each call with whether the engine of its session is an async one."""
        found = {}
        for site in self._code.calls:
            is_inside = site.caller in self._analysis.in_async_code and site.module not in self._facts.test_modules
            if not is_inside or site.is_quoted or not (makers := self._makers(site)):
                continue
            on_async = [
                self._at(at.module, node)
                for node, at in makers
                if any(self._analysis.is_async_value(arg.value, at) for arg in node.args)
            ]
            is_called = site.caller in self._in_loop and self._threaded.isdisjoint(site.within)
            if is_called and not self._is_reported(site, on_async):
                found[site.node] = bool(on_async)
        return found

    def _at(self, module: str, node: libcst.CSTNode) -> CallSite:
        return CallSite(module, *astuple(self._symbols.span_of(module, node)))

    def _is_reported(self, site: Site[libcst.Call], on_async: Collection[CallSite]) -> bool:
        """
        Tell whether the analysis has said it.

        It does so where the engine is given that is an async one, and of a call that may get an async session as well.
        """
        own = self._at(site.module, site.node)
        return any(
            item.site in on_async or (item.reason == MIXED and _is_around(item.site, own))
            for item in self._analysis.blocked
        )

    def _makers(self, site: Site[libcst.Call]) -> list[tuple[libcst.Call, Scope]]:
        """Return the calls that make a sync session, none when it is not certain: its own, and that of its factory."""
        call, scope, value = site.node, site.scope, self._symbols.origins.value
        func, name = call.func, self._symbols.resolve(without_subscript(call.func), scope) or ""
        if isinstance(func, libcst.Attribute) and func.attr.value == BEGIN and self._is_factory(func.value, scope):
            func = func.value
        elif value(call, scope).state != State.SYNC or not (
            self._symbols.is_subclass(name, names.SESSION)
            or names.FACTORY_RESULTS.get(name) == names.SESSION
            or self._is_factory(func, scope)
        ):
            return []
        behind = self._flow.behind((func, scope))
        return [(call, scope), *((node, at) for node, at in behind if isinstance(node, libcst.Call))]

    def _is_factory(self, node: libcst.BaseExpression, scope: Scope) -> bool:
        value = self._symbols.origins.value(node, scope)
        return value.kind == names.SESSIONMAKER and value.state == State.SYNC

    @cached_property
    def _in_loop(self) -> Collection[str]:
        """The functions that async code runs in its own thread; for the analysis, a lambda always runs there."""
        analysis, facts = self._analysis, self._facts
        starts = analysis.in_async_code & (analysis.to_async | facts.asynchronous)
        calls = facts.calls_that(lambda edge: self._threaded.isdisjoint(edge.within), with_threads=False)
        return nearest({name: name for name in starts}, calls)

    @cached_property
    def _threaded(self) -> set[libcst.CSTNode]:
        """The lambdas that are given to a thread."""
        given: list[Placed] = []
        for site in self._code.calls:
            func = site.node.func
            method = func.attr.value if isinstance(func, libcst.Attribute) else ""
            if method in names.THREAD_METHODS or self._symbols.resolve(func, site.scope) in names.THREADS:
                given += [(arg.value, site.scope) for arg in site.node.args]
        return {node for node, _ in self._flow.behind(*given) if isinstance(node, libcst.Lambda)}


def _is_around(outer: CallSite, inner: CallSite) -> bool:
    starts = (outer.line, outer.column) <= (inner.line, inner.column)
    ends = (inner.end_line, inner.end_column) <= (outer.end_line, outer.end_column)
    return outer.module == inner.module and starts and ends
