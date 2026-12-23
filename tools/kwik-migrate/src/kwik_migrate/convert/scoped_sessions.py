"""
The ``scoped_session(...)`` of a project, which gives a session for each thread (``CV024``).

All requests share the thread of the event loop, and so its session: what one adds, another one commits. There is one
entry where it is made, when code of the event loop uses it, or when its factory becomes an async one, whose sessions it
cannot await. What is done with it needs no entry of its own. In code that has its thread for itself, as a script or a
route that stays ``def`` has, it is right.

Not seen: one that a library makes, as ``db.session`` of an extension.
"""

from __future__ import annotations

from functools import cached_property
from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert.codes import entry
from kwik_migrate.convert.findings import MANY, listed
from kwik_migrate.convert.inference import argument, without_subscript
from kwik_migrate.convert.scopes import Entered

if TYPE_CHECKING:
    from kwik_migrate.convert.analysis import Analysis
    from kwik_migrate.convert.config import Config
    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.report import Entry

SCOPED = frozenset({"sqlalchemy.orm.scoped_session", "sqlalchemy.orm.scoping.scoped_session"})
SCOPE = "scopefunc"

MAKES = "`{}` makes a `scoped_session`, which has "
SHARED = "one session for each thread: in the event loop, all requests share it{}"
UNAWAITED = "sync sessions, and does not await what an async one does{}"
USED = ", as in {}"
PER_REQUEST = (
    "make a session for each request: take it as a parameter, as `session: Session` of `kwik.dependencies`, or enter "
    "one of the factory with `async with`; or make it an `async_scoped_session(factory, {})` of "
    "`sqlalchemy.ext.asyncio`, with an async factory, and await its methods, `remove()` too"
)
BY_TASK, OWN_SCOPE = "scopefunc=asyncio.current_task", "scopefunc=..."


def report(analysis: Analysis, config: Config) -> list[Entry]:  # noqa: ARG001
    """Return the entries of this module, in the order of the source."""
    return sorted(analysis.scoped_sessions.entries())


class ScopedSessions:
    """Finds these sessions in an analysed project, and what is done with them."""

    def __init__(self, analysis: Analysis) -> None:
        """Read the calls of the project."""
        self._analysis, self._flow = analysis, analysis.transactions.flow
        self._symbols, self._code = analysis.facts.symbols, analysis.facts.graph.code

    @cached_property
    def _made(self) -> dict[libcst.CSTNode, Site[libcst.Call]]:
        """The calls that make one."""
        return {
            site.node: site
            for site in self._code.calls
            if self._symbols.resolve(without_subscript(site.node.func), site.scope) in SCOPED and not site.is_quoted
        }

    def _behind(self, node: libcst.BaseExpression, scope: Scope) -> set[libcst.CSTNode]:
        """Return those that an expression may come from: itself, or as a session that it gives."""
        found, pending, seen = set(), [(node, scope)], set()
        while pending:
            behind = [placed for placed in self._flow.behind(*pending) if placed not in seen]
            seen.update(behind)
            found |= {one for one, _ in behind if one in self._made}
            pending = [
                (binding.context, binding.scope)
                for one, at in behind
                if isinstance(one, libcst.Name)
                for binding in self._symbols.possible_bindings(one.value, at)[1]
                if isinstance(binding, Entered)
            ]
        return found

    def is_use(self, call: libcst.Call, scope: Scope) -> bool:
        """Tell whether a call is one of a method of such a session."""
        is_method = bool(self._made) and isinstance(call.func, libcst.Attribute)
        return is_method and bool(self._behind(call.func.value, scope))

    @cached_property
    def _users(self) -> dict[libcst.CSTNode, dict[str, None]]:
        """Those that code of the event loop uses, each with the functions that do."""
        found: dict[libcst.CSTNode, dict[str, None]] = {}
        for site in self._code.calls if self._made else ():
            func = site.node.func
            holder = func.value if isinstance(func, libcst.Attribute) else func
            if self._analysis.reach.runs(site):
                for made in self._behind(holder, site.scope):
                    found.setdefault(made, {})[site.caller] = None
        return found

    @cached_property
    def reported(self) -> dict[libcst.CSTNode, Site[libcst.Call]]:
        """Those that have an entry."""
        return {
            made: site
            for made, site in self._made.items()
            if site.module not in self._analysis.facts.test_modules
            if made in self._users or self._has_async_factory(site)
        }

    @property
    def factories(self) -> set[libcst.BaseExpression | None]:
        """What gives these their session factory."""
        return {argument(site.node, 0, "session_factory") for site in self.reported.values()}

    def _has_async_factory(self, site: Site[libcst.Call]) -> bool:
        factory = argument(site.node, 0, "session_factory")
        return factory is not None and self._analysis.is_async_value(factory, site.scope)

    def entries(self) -> list[Entry]:
        """Return an entry for each of these."""
        found = []
        for made, site in self.reported.items():
            users = [f"`{name}`" for name in sorted(self._users.get(made, ()))]
            users = [*users[:MANY], f"{len(users) - MANY} more"] if len(users) > MANY else users
            used = USED.format(listed(users)) if users else ""
            has_scope = argument(site.node, 1, SCOPE) is not None
            message = MAKES.format(site.caller) + (UNAWAITED if has_scope else SHARED).format(used)
            fix = PER_REQUEST.format(OWN_SCOPE if has_scope else BY_TASK)
            place = self._symbols.span_of(site.module, made)
            found.append(entry("CV024", self._symbols.index.modules[site.module].path, place.line, message, fix))
        return found
