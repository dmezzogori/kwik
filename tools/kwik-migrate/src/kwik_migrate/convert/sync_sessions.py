"""
The sync sessions that async code makes by hand: they block the event loop, or raise on an async engine.

The special rewrites report each of them, and no report says anything else of what makes one, or of the functions that
use it. What the event loop runs is what ``blocking_reach`` finds, so a sync session blocks it where any other blocking
call does. On an async engine it raises wherever async code uses it, also in a thread. A factory that has such an engine
is what has to be changed, and not each place that gets a session of it. A test may block. When its engine becomes
async, it has the entry of the analysis (``CV030``), whose advice has a sync engine too.

A method that only a library calls, and a handler of events, have no entry here, although ``CV070`` and ``CV071`` count
what they call: a sync session of their own is what the report of session state tells them to have.
"""

from __future__ import annotations

from dataclasses import astuple, dataclass
from functools import cached_property
from typing import TYPE_CHECKING, TypeGuard

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.findings import GIVEN_SYNC_ONE, MIXED, NEEDS_ASYNC, NEEDS_SYNC
from kwik_migrate.convert.fixpoint import nearest
from kwik_migrate.convert.inference import without_subscript
from kwik_migrate.convert.scopes import Entered
from kwik_migrate.convert.sync_objects import sync_need
from kwik_migrate.convert.uses import CallSite, given_to
from kwik_migrate.convert.values import State

if TYPE_CHECKING:
    from collections.abc import Collection

    from kwik_migrate.convert.analysis import Analysis
    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.sites import Site

BEGIN = "begin"
"""A method of sessions, engines, connections and session factories."""


@dataclass(frozen=True)
class SyncSession:
    """What a call makes: a sync session, or a factory of them that ``has_async_engine``."""

    users: tuple[str, ...]
    """The functions that make the session, or get one of the factory."""
    has_async_engine: bool
    is_factory: bool


class SyncSessions:
    """Finds the calls that make a sync session in async code, but not in tests."""

    def __init__(self, analysis: Analysis) -> None:
        """Read the calls of an analysed project."""
        self._analysis, self._facts = analysis, analysis.facts
        self._symbols, self._code = analysis.facts.symbols, analysis.facts.graph.code
        self._flow = analysis.transactions.flow
        self._given_async = {item.site for item in analysis.blocked if item.reason == NEEDS_SYNC}
        """The calls that get an async object in the place of a sync one, also when only their callers show it."""

    def find(self) -> dict[libcst.Call, SyncSession]:
        """Return each call that has to be changed, with what it makes."""
        found: dict[libcst.Call, SyncSession] = {}
        for site in self._code.calls:
            if site.is_quoted or site.module in self._facts.test_modules or not (makers := self._makers(site)):
                continue
            on_async = [(node, at) for node, at in makers if self._gets_async(node, at)]
            is_run = self._analysis.reach.runs(site) or (on_async and site.caller in self._led_to)
            if not is_run or self._is_reported(site, {self._at(at.module, node) for node, at in on_async}):
                continue
            if site.node in self._for_coroutines:
                continue
            for node in [node for node, _ in on_async] or [site.node]:
                users = found[node].users if node in found else ()
                is_factory = node is not site.node
                found[node] = SyncSession((*users, site.caller), has_async_engine=bool(on_async), is_factory=is_factory)
        return found

    def _gets_async(self, call: libcst.Call, scope: Scope) -> bool:
        is_async = any(self._is_async(arg.value, scope) for arg in call.args)
        return is_async or self._at(scope.module, call) in self._given_async

    @cached_property
    def _led_to(self) -> frozenset[str]:
        """
        The functions that async code or a request leads to, in whatever thread.

        One counts too that is kept sync because its object has such a session, which is what cannot stay as it is.
        """
        starts = self._analysis.in_async_code | self._analysis.in_event_loop
        return frozenset(nearest({name: name for name in starts}, self._facts.called))

    @cached_property
    def _for_coroutines(self) -> set[libcst.BaseExpression]:
        """The sessions that a call gives to a coroutine function which needs an async one: the analysis says so."""
        at = {item.site for item in self._analysis.blocked if item.reason in {NEEDS_ASYNC, GIVEN_SYNC_ONE}}
        calls = [site for site in self._code.calls if at and self._at(site.module, site.node) in at]
        given = [(node, site.scope) for site in calls for node in given_to(site.node)]
        found = {node for node, _ in self._flow.behind(*given)}
        for name, scope in given:
            if isinstance(name, libcst.Name):
                _, bindings = self._symbols.possible_bindings(name.value, scope)
                found |= {binding.context for binding in bindings if isinstance(binding, Entered)}
        return found

    def _is_async(self, node: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether an object is an async one, also when only what a caller passes shows it, as to a constructor."""
        is_async = self._analysis.is_async_value
        return is_async(node, scope) or any(
            isinstance(made, libcst.Call) and is_async(made, at) for made, at in self._flow.behind((node, scope))
        )

    def _at(self, module: str, node: libcst.CSTNode) -> CallSite:
        return CallSite(module, *astuple(self._symbols.span_of(module, node)))

    def _is_reported(self, site: Site[libcst.Call], on_async: Collection[CallSite]) -> bool:
        """
        Tell whether the analysis has an entry that says more.

        It has one for an engine that both sides use, or that a test gives, and one for a call that may get an async
        session as well. That a call needs a sync engine is said here, with what to do in async code.
        """
        own = self._at(site.module, site.node)
        return any(
            (item.site in on_async and item.reason != NEEDS_SYNC) or (item.reason == MIXED and item.site.has(own))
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
        return [(call, scope), *((node, at) for node, at in behind if self._makes_factory(node, at))]

    def _makes_factory(self, node: libcst.CSTNode, scope: Scope) -> TypeGuard[libcst.Call]:
        """Tell whether a call makes a factory of sync sessions itself, and is not one of a function that does."""
        if not isinstance(node, libcst.Call):
            return False
        need = sync_need(node, scope, self._symbols)
        name = self._symbols.resolve(without_subscript(node.func), scope) or ""
        is_of_kwik = names.FACTORY_RESULTS.get(name) == names.SESSIONMAKER
        return is_of_kwik or (need is not None and need.kind == "maker")

    def _is_factory(self, node: libcst.BaseExpression, scope: Scope) -> bool:
        value = self._symbols.origins.value(node, scope)
        return value.kind == names.SESSIONMAKER and value.state == State.SYNC
