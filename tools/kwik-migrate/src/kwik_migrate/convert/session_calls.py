"""
The calls of the methods of sessions, and whether their session is an async one once the project is converted.

The reports on what a function does with a session, and on the objects it loads with one, both start from these.
"""

from __future__ import annotations

import ast
from dataclasses import astuple, dataclass, field
from typing import TYPE_CHECKING, Literal

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.fixpoint import _around
from kwik_migrate.convert.resolve import Resolved, resolve_call
from kwik_migrate.convert.uses import CallSite

if TYPE_CHECKING:
    from collections.abc import Collection, Iterator

    from kwik_migrate.convert.analysis import Analysis
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.index import ModuleInfo

SessionState = Literal["async", "sync", "unchanged"]
"""
What the session of a call is once the project is converted: an ``async`` one, or a ``sync`` one for certain. It is
``unchanged`` when it could be async and stays what it is: in code that is not run in the event loop, or made by a
factory that is not rewritten.
"""

ASYNC_SESSION = "AsyncSession"


@dataclass(frozen=True, eq=False)
class SessionCall:
    """A call of ``method`` on a session."""

    site: Site[libcst.Call] = field(repr=False)
    method: str
    state: SessionState
    needs: frozenset[CallSite]
    """The factories of kwik that the session comes from."""


def is_inside(function: str, others: Collection[str]) -> bool:
    """Tell whether a function is one of ``others``, or is defined in one of them."""
    return any(name in others for name in _around(function))


def shown(module: ModuleInfo, node: libcst.CSTNode) -> str:
    """Return the code of an expression on one line, without comments."""
    code = module.wrapper.module.code_for_node(node)
    return ast.unparse(ast.parse(f"({code}\n)", mode="eval"))


class SessionCalls:
    """Reads the calls of an analysed project."""

    def __init__(self, analysis: Analysis) -> None:
        """Read the calls of the project of ``analysis``."""
        self._analysis = analysis
        self.symbols = analysis.facts.symbols
        self._code = analysis.facts.graph.code
        self._rewritten = analysis.factory_sites.keys() | analysis.maker_calls.keys()
        self.sites = {site.node: site for site in self._code.calls if not site.is_quoted}
        """The calls of the project, by their node."""

    def read(self, call: libcst.Call) -> SessionCall | None:
        """
        Return ``call`` as a call of a session, None when nothing proves that it is one.

        The parameter of a lambda, or the variable of a comprehension, is never proven to be a session: that of
        ``run_sync(lambda session: ...)`` is a sync one.
        """
        site = self.sites.get(call)
        if site is None or not isinstance(call.func, libcst.Attribute) or self._code.is_bound(call.func):
            return None
        symbols = self.symbols
        found = resolve_call(call, module=site.module, function=site.owner, symbols=symbols, manifest=symbols.manifest)
        if not isinstance(found, Resolved) or not found.kind.startswith("session"):
            return None
        if found.owner is None:
            is_session = symbols.origins.value(call.func.value, site.scope).kind == names.SESSION
            return SessionCall(site, found.target, "sync", frozenset()) if is_session else None
        if found.owner != ASYNC_SESSION:
            return None
        needs = frozenset(CallSite(item.module, *astuple(item.span)) for item in found.conditions)
        is_async = site.caller in self._analysis.in_event_loop and needs <= self._rewritten
        return SessionCall(site, found.target, "async" if is_async else "unchanged", needs)

    def runs_in_loop(self, function: str | None) -> bool:
        """Tell whether a function runs in the event loop."""
        return function in self._analysis.in_event_loop

    def is_rewritten(self, needs: frozenset[CallSite]) -> bool:
        """Tell whether a session comes from factories of kwik, and all of them are rewritten."""
        return bool(needs) and needs <= self._rewritten

    def all(self) -> Iterator[SessionCall]:
        """Yield the calls of sessions, module by module."""
        for call in self.sites:
            if (found := self.read(call)) is not None:
                yield found
