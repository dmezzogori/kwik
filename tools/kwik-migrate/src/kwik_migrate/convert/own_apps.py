"""
The applications that tests make for themselves, and what takes the place of the session of a request there.

A sync client that a test makes by hand for such an application works in 2.0 as it is: the requests have sessions of
their own, in the event loop of the client. That is not so when they share the session of the test, because something
overrides the dependency for it or the test has one, when the test sets the session factory of the application, or when
an ``IdentityAwareTestClient`` awaits them (``OwnApps.may_stay``).

A dependency of the project that makes a sync session, and stays sync, gives code that awaits nothing its session: an
override with an async one is wrong (``OwnApps.given_to_sync``). It is right where all that gets it is a coroutine
function or makes a ``Context`` of kwik, which refuses a sync one, and no code uses the session as a sync one. What a
thread, a background task or a library is given the session for is not followed, so it may do that. A script that calls
the dependency itself has the session of that, and not the one of the test.

An override is right when all it gives is an async session once the project is converted, or a mock with the class of
one as its ``spec`` (``OwnApps.is_right``). On the application of kwik's client none may be left when the test ends
(``OwnApps.left_in_client``).

Not seen is what goes through a variable: ``given = app.dependency_overrides`` and ``given[_get_session] = ...``, or
``state = app.state`` and ``state.SessionLocal = ...``.
"""

from __future__ import annotations

from functools import cached_property
from itertools import dropwhile, takewhile
from typing import TYPE_CHECKING, Any, NamedTuple, cast

import libcst
import libcst.matchers as m

from kwik_migrate.convert import names
from kwik_migrate.convert.given_to_sync import context_session
from kwik_migrate.convert.inference import argument
from kwik_migrate.convert.patches import (
    GIVE_SYNC_THERE,
    MAKE_SAME_KIND,
    MOCKS,
    OVERRIDES,
    is_session_dependency,
    overrides_in,
)
from kwik_migrate.convert.resolve import method_of
from kwik_migrate.convert.scopes import Received, parameters_of
from kwik_migrate.convert.session_calls import ASYNC_SESSION
from kwik_migrate.convert.sites import Code
from kwik_migrate.convert.symbols import FunctionInfo
from kwik_migrate.convert.tables import makes_text
from kwik_migrate.convert.tests_graph import graph_of
from kwik_migrate.convert.values import State

if TYPE_CHECKING:
    from collections.abc import Iterator

    from kwik_migrate.convert.analysis import Analysis
    from kwik_migrate.convert.scopes import RawFunction, Scope
    from kwik_migrate.convert.sites import Site

APPS = (names.FASTAPI, names.STARLETTE, names.KWIK)
STATE, FACTORY = names.APP_SESSION_FACTORY
SETS_FACTORY = m.Attribute(value=m.Attribute(attr=m.Name(STATE)), attr=m.Name(FACTORY))
IS_FACTORY = m.MatchIfTrue(lambda text: text.strip("'\"") == FACTORY)
SETS_FACTORY_BY_NAME = m.Call(
    args=[m.Arg(m.Attribute(attr=m.Name(STATE))), m.Arg(m.SimpleString(IS_FACTORY)), m.AtLeastN(n=1)]
)
"""``setattr(app.state, "SessionLocal", ...)``, also of ``monkeypatch``, and ``patch.object``."""
MONKEYPATCH = "monkeypatch"
BY_MONKEYPATCH = m.Call(func=m.Attribute(value=m.Name(MONKEYPATCH), attr=m.Name("setitem")))
BY_PATCH = m.Call(func=m.Attribute(attr=m.Name("dict")))
"""An override that is undone by itself, with the fixture and with the block."""
OF_APP, KEY = m.Attribute(attr=m.Name(OVERRIDES)), m.SaveMatchedNode(m.DoNotCare(), "key")
CLEARS = m.Call(func=m.Attribute(value=OF_APP, attr=m.Name("clear")))
TAKES_OUT = m.Call(func=m.Attribute(value=OF_APP, attr=m.Name("pop")), args=[m.Arg(KEY), m.ZeroOrMore()]) | m.Del(
    m.Subscript(value=OF_APP, slice=[m.SubscriptElement(m.Index(KEY))])
)

ONLY_ASK = names.ONLY_NEED_VALUES | {names.CAST}
"""The functions that say what a session is, or give it back: what they give has its own uses."""
ADDS_TASK = m.Attribute(attr=m.Name("add_task")) | m.Name("BackgroundTask")
"""What runs a function after the response, and awaits a coroutine function: a method of the session is one."""


class _Overridden(NamedTuple):
    """A dependency that a test overrides ``at`` a place, inside a ``node``, on an application."""

    node: libcst.CSTNode
    at: Site[Any]
    dependency: libcst.BaseExpression
    value: libcst.BaseExpression
    app: libcst.BaseExpression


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
        return bool(given) and all(one is not None and self.is_async(one, at) for one, at in given)

    def is_async(self, value: libcst.BaseExpression, scope: Scope) -> bool:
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

    @cached_property
    def replaced(self) -> dict[libcst.CSTNode, tuple[Site[Any], str]]:
        """What gives an async session in the place of a dependency with a sync one: where it is, and its name."""
        symbols, converted = self._symbols, self._analysis.to_async
        found: dict[libcst.CSTNode, tuple[Site[Any], str]] = {}
        for site, dependency, value in (one for code in self._code for one in overrides_in(code, symbols)):
            name = symbols.resolve(dependency, site.scope) or ""
            raws = [
                raw for raw in symbols.definitions_of(name) if raw.node.asynchronous is None and name not in converted
            ]
            given = [symbols.origins.value(one, raw.scope) for raw in raws for one in (*raw.yielded, *raw.returned)]
            is_sync = bool(given) and all(one.state == State.SYNC and one.kind == names.SESSION for one in given)
            if is_sync and self.is_right(value, site.scope):
                found[site.node] = site, name
        return found

    @cached_property
    def given_to_sync(self) -> dict[libcst.CSTNode, tuple[Site[Any], str]]:
        """Those of ``replaced`` that something gets which awaits nothing."""
        return {node: one for node, one in self.replaced.items() if not self._is_right_for(one[1])}

    def _is_right_for(self, dependency: str) -> bool:
        """Tell whether an async session is right for all that gets the one of a dependency, as far as that is seen."""
        getting = {raw.name for (raw, _), given in self._injected.items() if dependency in given}
        making = {site.caller for site in self._contexts.values()}
        are_right = all(
            name in making or self._analysis.can_await(self._symbols.functions.get(name)) for name in getting
        )
        return bool(getting) and are_right and dependency not in self._used_as_sync

    @cached_property
    def _injected(self) -> dict[tuple[RawFunction, int], set[str]]:
        """The dependencies and fixtures whose values a parameter is filled with, by its function and its place."""
        flow, functions = self._analysis.transactions.flow, self._symbols.raw_functions.values()
        params = [(raw, place, param) for raw in functions for place, (_, param) in enumerate(raw.parameters)]
        return {(raw, place): {at.name for _, at in flow.injected(raw, param)} for raw, place, param in params}

    @cached_property
    def _contexts(self) -> dict[libcst.CSTNode, Site[libcst.Call]]:
        """The calls that make a ``Context`` of kwik with a session."""
        calls = self._analysis.facts.graph.code.calls
        return {site.node: site for site in calls if context_session(site, self._symbols) is not None}

    @cached_property
    def in_contexts(self) -> dict[str, str]:
        """What gives a ``Context`` a sync session, directly or not, by its name: each with what makes the context."""
        flow, found = self._analysis.transactions.flow, dict[str, str]()
        for site in self._contexts.values():
            for name in flow.all_sync_sources(*_what_context_gets(site)):
                found.setdefault(name, site.caller)
        return found

    @cached_property
    def _used_as_sync(self) -> set[str]:
        """
        The dependencies whose session some code uses as a sync one, or may do so.

        It calls a method of it that has to be awaited, and does not await it, or gives it to code that is not followed.
        """
        found = set[str]()
        for site in self._analysis.facts.graph.code.calls:
            for used in (*self._called_on(site), *self._handed_on(site)):
                found |= self._injected_in(used, site.scope)
        return found

    def _called_on(self, site: Site[libcst.Call]) -> Iterator[libcst.BaseExpression]:
        """Yield the session of which a call is a method that has to be awaited, when nothing awaits it."""
        if not isinstance(func := site.node.func, libcst.Attribute):
            return
        method = method_of(ASYNC_SESSION, func.attr.value, self._symbols.manifest)
        value = self._symbols.origins.value(func.value, site.scope)
        is_awaited = value.state == State.ASYNC and self._analysis.can_await(site.owner)
        is_used = value.kind == names.SESSION if method is None else method.awaitable or method.context_manager
        if is_used and not is_awaited:
            yield func.value

    def _handed_on(self, site: Site[libcst.Call]) -> Iterator[libcst.BaseExpression]:
        """Yield what a call gives to code that is not followed, unless that only asks what it is."""
        symbols, call, scope = self._symbols, site.node, site.scope
        name, classes = symbols.resolve(call.func, scope) or "", symbols.classes_named(call.func, scope)
        is_followed = bool(symbols.functions_behind(call.func, scope)) or call in self._contexts
        is_followed = is_followed or any(symbols.find_method(cls, "__init__") for cls in classes)
        is_of_kwik = name.startswith("kwik.") and name not in names.SESSION_SCOPES  # which uses the session there
        if is_followed or is_of_kwik or name in ONLY_ASK or makes_text(call):
            return
        for value in (arg.value for arg in call.args):
            if symbols.functions_behind(value, scope):
                continue  # ``Depends(get_db)`` gets a function, and not what that gives
            yield value
            if isinstance(value, libcst.Attribute) and not m.matches(call.func, ADDS_TASK):
                method = method_of(ASYNC_SESSION, value.attr.value, symbols.manifest)
                if method is not None and method.awaitable:  # as in ``run_in_threadpool(session.scalar, query)``
                    yield value.value

    def _injected_in(self, node: libcst.BaseExpression, scope: Scope) -> set[str]:
        """Return the dependencies whose value FastAPI gives an expression, directly or in a ``Context``."""
        flow, symbols, found = self._analysis.transactions.flow, self._symbols, set[str]()
        starts = [(node, scope), *flow.entered_as(node, scope)]
        for start in starts:  # it grows
            for one, at in flow.behind(start):
                if isinstance(one, libcst.Name):
                    _, bindings = symbols.possible_bindings(one.value, at)
                    places = [(it.function, it.position) for it in bindings if isinstance(it, Received)]
                    found = found.union(*(self._injected.get(place, ()) for place in places))
                elif isinstance(one, libcst.Attribute) and one.attr.value == names.CONTEXT_SESSION:
                    holders = flow.behind((one.value, at))
                    made = [_what_context_gets(self._contexts[it]) for it, _ in holders if it in self._contexts]
                    starts += [given for given in made if given not in starts]
                    classes = filter(None, (symbols.type_of(*holder) for holder in holders))
                    if not made and all(symbols.is_subclass(cls, names.CONTEXT) for cls in classes):
                        found |= self.in_contexts.keys()  # which one is not known
        return found

    def fix_of(self, name: str) -> str:
        """Return what to do about an async session in the place of that of a dependency or factory."""
        fix = MAKE_SAME_KIND.format(name)
        return fix if name in self.in_contexts else f"{fix}; or {GIVE_SYNC_THERE}"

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

    def _overrides(self) -> Iterator[_Overridden]:
        """Yield what the tests override."""
        parts = [(target, Code(stored=[(target, site)])) for code in self._code for target, site in code.stored]
        parts += [(site.node, Code(calls=[site])) for site in self._sites.values()]
        for node, code in parts:
            for at, dependency, value in overrides_in(code, self._symbols):
                for holder in m.findall(node, m.Attribute(attr=m.Name(OVERRIDES))):
                    yield _Overridden(node, at, dependency, value, libcst.ensure_type(holder, libcst.Attribute).value)

    @cached_property
    def left_in_client(self) -> set[libcst.CSTNode]:
        """
        The overrides on the application of kwik's client that nothing there takes out again, which it refuses.

        One that the tests do not make is that of the client, under whatever name.
        """
        is_of_client = self._graph.clients.is_app_of_client
        return {
            one.at.node
            for one in self._overrides()
            if is_of_client(one.app, one.at.scope) or not self._made_for(one.app, one.at.scope)
            if not self._is_taken_out(one)
        }

    def _is_taken_out(self, one: _Overridden) -> bool:
        """
        Tell whether what overrides a dependency, or the function around it, takes it out before the client ends.

        Only what comes after the override does. Not seen are ``dependency_overrides = {}`` and what a finalizer calls.
        """
        owner, scope, graph = one.at.owner, one.at.scope, self._graph
        if m.matches(one.node, BY_PATCH) or not isinstance(owner, FunctionInfo):
            return m.matches(one.node, BY_PATCH)
        if m.matches(one.node, BY_MONKEYPATCH):  # pytest takes down last what it sets up first
            before = [*takewhile(lambda name: name != MONKEYPATCH, graph.requests(owner.name))]
            return any(it.kwik == names.CLIENT for name in before for it in graph.set_up_for(name, owner.name))
        name, here = self._symbols.resolve(one.dependency, scope), m.MatchIfTrue(lambda node: node is one.node)
        found = m.findall(owner.node.body, CLEARS | TAKES_OUT | here)
        after = [*dropwhile(lambda node: node is not one.node, found)][1:]
        taking = [node for node in after if self._is_on_same(node, one)]
        keys = [cast("libcst.BaseExpression", at["key"]) for node in taking if (at := m.extract(node, TAKES_OUT))]
        is_clear = any(m.matches(node, CLEARS) for node in taking)
        return is_clear or any(self._symbols.resolve(key, scope) == name for key in keys)

    def _is_on_same(self, node: libcst.CSTNode, one: _Overridden) -> bool:
        """Tell whether something takes an override out of the application that it is on, as far as that is known."""
        scope, apps = one.at.scope, [libcst.ensure_type(at, libcst.Attribute).value for at in m.findall(node, OF_APP)]
        own = self._made_for(one.app, scope)
        return any(self._made_for(app, scope) == own for app in apps)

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
        if app is None or site.node in self._awaited:
            return False
        if site.caller in self._symbols.functions and self._graph.has_session(site.caller):
            return False  # which the application may be given then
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
        """The applications for whose requests something in the tests gives the session, or the factory of it."""
        found: set[libcst.Call] = set()
        for one in self._overrides():
            scope = one.at.scope
            if is_session_dependency(one.dependency, scope, self._symbols) or self.is_right(one.value, scope):
                found |= self._made_for(one.app, scope)
        setting: set[str] = set()
        """The functions that set the factory of an application, which may be the lifespan of one."""
        for code in self._code:
            for target, site in code.stored:
                if m.matches(target, SETS_FACTORY):
                    state = libcst.ensure_type(libcst.ensure_type(target, libcst.Attribute).value, libcst.Attribute)
                    found |= self._made_for(state.value, site.scope)
                    setting.add(site.caller)
        for call, site in self._sites.items():
            if m.matches(call, SETS_FACTORY_BY_NAME):
                state = libcst.ensure_type(call.args[0].value, libcst.Attribute)
                found |= self._made_for(state.value, site.scope)
                setting.add(site.caller)
        for call, site in self._sites.items():
            lifespan = argument(call, None, "lifespan")
            if lifespan is not None and any(one.name in setting for one in self._graph.things(lifespan, site.scope)):
                found.add(call)
        return found


def _what_context_gets(site: Site[libcst.Call]) -> tuple[libcst.BaseExpression, Scope]:
    """Return the session that a call gives a ``Context``, which it has."""
    return cast("libcst.BaseExpression", argument(site.node, 0, names.CONTEXT_SESSION)), site.scope
