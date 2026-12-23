"""
The applications that tests make for themselves, and what takes the place of the session of a request there.

A sync client that a test makes by hand for such an application works in 2.0 as it is: the requests have sessions of
their own, in the event loop of the client. That is not so when they share the session of the test, because something
overrides the dependency for it or the test has one, or when an ``IdentityAwareTestClient`` awaits them
(``OwnApps.may_stay``).

An override is right when all it gives is an async session once the project is converted, or a mock with the class of
one as its ``spec`` (``OwnApps.is_right``).
"""

from __future__ import annotations

from functools import cached_property
from typing import TYPE_CHECKING

import libcst
import libcst.matchers as m

from kwik_migrate.convert import names
from kwik_migrate.convert.inference import argument
from kwik_migrate.convert.patches import MOCKS, OVERRIDES, is_session_dependency, overrides_in
from kwik_migrate.convert.scopes import parameters_of
from kwik_migrate.convert.sites import Code
from kwik_migrate.convert.tests_graph import graph_of

if TYPE_CHECKING:
    from collections.abc import Iterator

    from kwik_migrate.convert.analysis import Analysis
    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.sites import Site

SESSION = "session"
"""The fixture of kwik with the session of the test."""
APPS = (names.FASTAPI, names.STARLETTE, names.KWIK)


class OwnApps:
    """Answers for the tests of a converted project."""

    def __init__(self, analysis: Analysis) -> None:
        """Read all modules of the tests once."""
        self._analysis, self._graph, self._symbols = analysis, graph_of(analysis), analysis.facts.symbols
        self._code = self._graph.clients.code.values()
        self._sites = {site.node: site for code in self._code for site in code.calls}

    # -- what takes the place of a session ---------------------------------------------------------------------

    def is_right(self, value: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether what an override puts in the place of a session is an async one in 2.0."""
        given = [*self._given(value, scope)]
        return bool(given) and all(one is not None and self._is_async(one, at) for one, at in given)

    def _is_async(self, value: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether an object is an async session, or a mock of one."""
        if self._analysis.is_async_value(value, scope) or self._graph.is_async_fixture(value, scope):
            return True
        made = self._graph.clients.made_behind(value, scope)
        return bool(made) and all(map(self._is_async_mock, made))

    def _is_async_mock(self, call: libcst.Call) -> bool:
        site, spec = self._sites.get(call), argument(call, 0, "spec", "spec_set")
        if site is None or spec is None or self._symbols.resolve(call.func, site.scope) not in MOCKS:
            return False
        return self._symbols.is_subclass(self._symbols.resolve(spec, site.scope) or "", names.ASYNC_SESSION)

    def gives_mock(self, value: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether it is a mock, with which a test sees what the application does with its session."""
        given = ((one, at) for one, at in self._given(value, scope) if one is not None)
        return any(thing.name in MOCKS for one in given for thing in self._graph.things(*one))

    def _given(
        self, value: libcst.BaseExpression, scope: Scope
    ) -> Iterator[tuple[libcst.BaseExpression | None, Scope]]:
        """Yield what an override gives, each with its scope; None stands for what is not known."""
        if isinstance(value, libcst.Lambda):
            yield (None if any(parameters_of(value.params)) else value.body), scope
            return
        for thing in self._graph.things(value, scope):
            definitions = self._symbols.definitions_of(thing.name) if thing.kind == "function" else []
            for raw in definitions:
                yield from ((one, raw.scope) for one in (raw.yielded if raw.is_generator else raw.returned))
            if not definitions:
                yield None, scope

    # -- clients that are made by hand -------------------------------------------------------------------------

    @cached_property
    def started(self) -> set[libcst.Call]:
        """The clients that a ``with`` enters, there or where a function gives them: it runs the lifespan."""
        clients = self._graph.clients
        return {
            made for code in self._code for site in code.entered for made in clients.made_behind(site.node, site.scope)
        }

    def may_stay(self, site: Site[libcst.Call]) -> bool:
        """Tell whether a client that is made by hand is for an application of the tests, and works as it is."""
        app = argument(site.node, 0, "app")
        if app is None or site.node in self._awaited or self._has_session(site.caller):
            return False
        made = self._made_for(app, site.scope)
        return bool(made) and made.isdisjoint(self._sharing)

    def _made_for(self, app: libcst.BaseExpression, scope: Scope) -> set[libcst.Call]:
        """
        Return the calls in tests that make an application, none when it may be another one.

        It may be the ``app`` of a ``Kwik``, and what a function makes that gets it stands for it.
        """
        whole = app.value if isinstance(app, libcst.Attribute) and app.attr.value == "app" else app
        made = self._graph.clients.made_behind(whole, scope)
        if made and all(map(self._makes_app, made)):
            return made
        given = [self._made_for(arg.value, scope) for arg in app.args] if isinstance(app, libcst.Call) else []
        return set[libcst.Call]().union(*given)

    def _makes_app(self, call: libcst.Call) -> bool:
        site = self._sites.get(call)
        name = "" if site is None else self._symbols.resolve(call.func, site.scope) or ""
        return any(self._symbols.is_subclass(name, app) for app in APPS)

    @cached_property
    def _awaited(self) -> set[libcst.Call]:
        """The clients whose requests an ``IdentityAwareTestClient`` sends, and awaits in 2.0."""
        found: set[libcst.Call] = set()
        for call, site in self._sites.items():
            name = self._symbols.canonical(self._symbols.resolve(call.func, site.scope) or "")
            wrapped = argument(call, 0, "client")
            if wrapped is not None and self._symbols.is_subclass(name, names.IDENTITY_CLIENT):
                found |= self._graph.clients.made_behind(wrapped, site.scope)
        return found

    @cached_property
    def _sharing(self) -> set[libcst.Call]:
        """The applications for whose requests something in the tests overrides the session."""
        parts = [(target, site, Code(stored=[(target, site)])) for code in self._code for target, site in code.stored]
        parts += [(site.node, site, Code(calls=[site])) for site in self._sites.values()]
        found: set[libcst.Call] = set()
        for node, site, code in parts:
            for at, dependency, value in overrides_in(code, self._symbols):
                if is_session_dependency(dependency, at.scope, self._symbols) or self.is_right(value, at.scope):
                    for holder in m.findall(node, m.Attribute(attr=m.Name(OVERRIDES))):
                        found |= self._made_for(libcst.ensure_type(holder, libcst.Attribute).value, site.scope)
        return found

    def _has_session(self, function: str) -> bool:
        """Tell whether kwik's session is set up for a test or fixture, which the application may be given then."""
        is_known = function in self._symbols.functions
        return is_known and any(one.kwik == SESSION for one in self._graph.set_up_by(function))
