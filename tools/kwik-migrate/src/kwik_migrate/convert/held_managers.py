"""
The async context managers that no ``with`` enters where they are made, as in ``transaction = session.begin()``.

The special rewrites report one that nothing starts, and one that is ended without ``await``. Their entry says what to
do with the calls that end it as well, so the reports leave these out. What becomes of one is what ``held`` says.
"""

from __future__ import annotations

from dataclasses import astuple
from functools import cached_property
from typing import TYPE_CHECKING, Literal

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.flow import ENDS
from kwik_migrate.convert.inference import argument, without_subscript
from kwik_migrate.convert.resolve import method_of
from kwik_migrate.convert.sync_sessions import BEGIN
from kwik_migrate.convert.uses import CallSite

if TYPE_CHECKING:
    from collections.abc import Mapping

    from kwik_migrate.convert.analysis import Analysis
    from kwik_migrate.convert.sites import Site

Maker = Literal["factory", "engine", "connection", "session", "scope", "open"]
"""
What makes a context manager: a method of a session factory or of one of the others, or a ``scope`` of kwik.

``open`` is a connection that has to stay unopened, since only what does the same as ``with`` gets it.
"""

MAKERS: dict[str, Maker] = {"AsyncEngine": "engine", "AsyncConnection": "connection", "AsyncSession": "session"}
CALLED = ENDS.union(*names.TRANSACTION_METHODS.values())
"""What is called on a transaction once it is begun."""


class HeldManagers:
    """Finds these context managers in an analysed project."""

    def __init__(self, analysis: Analysis) -> None:
        """Read the calls of the project."""
        self._analysis, self._transactions = analysis, analysis.transactions
        self._symbols, self._code = analysis.facts.symbols, analysis.facts.graph.code
        self._sites = {site.node: site for site in self._code.calls}
        self._left: dict[libcst.CSTNode, bool] = {}

    @cached_property
    def makers(self) -> Mapping[libcst.Call, Maker]:
        """The calls that give one, each with what makes it, without those that the analysis reports."""
        entered = {site.node for site in self._code.entered}
        found = {}
        for site in self._code.calls:
            if site.node in entered or (maker := self._maker(site)) is None:
                continue
            place = CallSite(site.module, *astuple(self._symbols.span_of(site.module, site.node)))
            if place not in self._analysis.reported:
                found[site.node] = maker
        return found

    def _maker(self, site: Site[libcst.Call]) -> Maker | None:
        call, analysis = site.node, self._analysis
        if self._symbols.resolve(without_subscript(call.func), site.scope) in names.SESSION_CONTEXTS:
            given = argument(call, 0, "session", "engine")
            is_async = given is not None and analysis.async_class(given, site.owner, site.scope) is not None
            return "scope" if is_async else None
        if not isinstance(call.func, libcst.Attribute):
            return None
        if call.func.attr.value == BEGIN and analysis.is_async_factory(call.func.value, site.owner, site.scope):
            return "factory"
        found = analysis.async_method(call, site.owner, site.scope)
        if found is None or found.owner is None:
            return None
        known = method_of(found.owner, found.target, self._symbols.manifest)
        if known is not None and known.awaitable and analysis.facts.uses.managers.get(call) == "kept":
            return "open"
        is_manager = known is not None and known.context_manager and not known.awaitable
        return MAKERS.get(found.owner) if is_manager else None

    @cached_property
    def reported(self) -> frozenset[libcst.CSTNode]:
        """Those of these calls that have an entry: nothing starts what they give, or something ends it in vain."""
        ends_in_vain = self._transactions.ends_in_vain
        return frozenset(call for call in self.makers if self.is_left(call) or ends_in_vain(call))

    def is_left(self, call: libcst.CSTNode) -> bool:
        """
        Tell whether nothing in sight starts what a call gives, or a plain ``with`` enters it.

        What becomes of it says so (``Uses.managers``). Only of one that goes out of sight it is read back from there
        whether other code may start it (``flow``), since that follows dependencies, fixtures and generators too.
        """
        if call not in self._left:
            self._left[call] = self._is_left(self._sites[call])
        return self._left[call]

    def _is_left(self, site: Site[libcst.Call]) -> bool:
        match self._analysis.facts.uses.manager_of(site):
            case "started" | "called":
                return False
            case "used":  # the conversion begins it, or nothing can
                return site.node not in self._code.awaited and not self._analysis.awaits(site)
            case "kept":  # what a function returns, its callers may start
                fates = self._analysis.facts.uses.held.fates(site, is_manager=True)
                return any(isinstance(fate.node, libcst.Call) for fate in fates if fate.kind == "entered")
            case "lost":
                return self._transactions.is_left(site.node)
        return True

    def is_end_of_reported(self, site: Site[libcst.Call]) -> bool:
        """Tell whether a call is one of a transaction that has an entry, or may be."""
        match site.node.func:
            case libcst.Attribute(value=value, attr=libcst.Name(value=method)) if method in CALLED and self.reported:
                return not self.reported.isdisjoint(self._transactions.behind((value, site.scope)))
        return False
