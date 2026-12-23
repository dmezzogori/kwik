"""
What tests do with a client that does not work with kwik's async one, or that cannot be followed.

A client that a test makes by hand stays a sync one and is reported where it is made: as something to look at when it is
for an application of the tests and works as it is (``own_apps``), and else as an edit. So is what kwik's client cannot
do: requests from several threads, ``with client``, and the members of ``TestClient`` that it does not have. When the
client is given to something that is not followed, nothing shows that its requests are awaited there. A client that
sends them as a user needs settings to sign tokens with.

Not seen is a client that leaves a tuple in another way than by an unpacking or a plain index: ``pair[-1]``,
``pair[i]``, ``pair[:1]``, ``match pair``, ``iter(pair)`` and ``pair + (1,)``. Nor is one that a fixture gives by a
lambda, as with ``return lambda name: as_user(client, name)`` and ``with login("ann") as api``, by an object whose
``__call__`` is a context manager, or that ``stack.enter_context(...)`` gives.
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, cast

import libcst
import libcst.matchers as m
from libcst.metadata import ParentNodeProvider

from kwik_migrate.convert import names
from kwik_migrate.convert.client_hooks import ClientHooks
from kwik_migrate.convert.clients import FUNCTION, Finding, scope_of
from kwik_migrate.convert.findings import BIND_SESSIONS
from kwik_migrate.convert.given_hooks import EVENT_HOOKS
from kwik_migrate.convert.inference import argument, is_none
from kwik_migrate.convert.patches import code_of, is_inside
from kwik_migrate.convert.sites import Code
from kwik_migrate.convert.symbols import FunctionInfo
from kwik_migrate.convert.task_shapes import site_of

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from kwik_migrate.convert.analysis import Analysis
    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.convert.tests_graph import FixtureGraph

OF_APP = m.Attribute(value=m.SaveMatchedNode(m.DoNotCare(), "client"), attr=m.Name("app"))
OPENS_SOCKET = m.Attribute(
    value=m.SaveMatchedNode(m.Call(args=[m.Arg(OF_APP)]), "made"), attr=m.Name("websocket_connect")
)
"""``TestClient(client.app).websocket_connect``."""
FOLLOWED = ("builtins.", "kwik.")
"""What takes a client and does nothing with it that has to be awaited, or awaits it."""

BY_HAND = "a client is made by hand here, and it stays a sync one"
OF_TESTED = (
    "request `client` in its place; for a second client next to that one, take "
    '`client.sibling(client_address=("testclient", 50001))`, which has headers and cookies of its own. Then convert '
    "again: the requests of both are awaited"
)
OF_OTHER = (
    "for the application of `kwik_app`, request the fixture `client`; for another one, make a "
    f"`kwik.testing.KwikClient(app)` in each test, inside {BIND_SESSIONS}{{}}. `await` the requests of either"
)
LEAVE_OWN = (
    "leave it: it works as it is, with an application of the test's own. When its requests have to share the session "
    "of the test, "
)
WITH_LIFESPAN = (
    ". The `with` also ran the lifespan of the application: `kwik.testing.lifespan.LifespanTask(app)` does, with "
    "`await` of its `start()` before that block and of its `stop()` after it"
)
WITHOUT_RAISING = (
    ". Where the test needs the response of an error, take `client.sibling(raise_server_exceptions=False)`, or give "
    "that argument to `KwikClient`: else the client raises what the application does"
)
WITHOUT_SETTINGS = (
    "this client gets no settings to sign the tokens of a user with: in 1.x it could log in with a password then, and "
    "in 2.0 it raises at the first request"
)
GIVE_SETTINGS = (
    "pass `settings`, as the fixture of that name, or wrap a client of a `Kwik` application whose lifespan runs"
)
IN_PLACE = "`{}` takes the place of kwik's fixture `client`, and makes a client by hand, which stays a sync one"
TAKE_KWIKS = (
    "remove it, and convert again: kwik's `client` sends its requests to `kwik_app.app`, whose sessions are on the "
    "connection of the test. Another application goes to an override of `kwik_app`, and what else it sets to a fixture "
    "that requests `client`"
)
FOR_SEVERAL = "`{}` takes the place of kwik's fixture `client`, and makes one sync client by hand for several tests"
TAKE_ONE_EACH = (
    "remove it, and convert again: kwik's `client` is made for each test, so the cookies and headers that one test "
    "sets, and what its requests commit, are gone in the next one. What several tests need goes to a fixture that "
    "requests `client`"
)
IN_THREADS = "requests of `client` are sent from other threads here, and in 2.0 they are coroutines"
CONCURRENTLY = (
    "`await` one after the other; when they have to overlap, take the fixture `concurrent_client` in a test without "
    "`session`, and send them with `await asyncio.gather(...)`"
)
MIXED = "`{}` is kwik's `client`, whose requests are coroutines, for some callers, and nothing shows that it is for all"
SEPARATE = "give it kwik's `client` everywhere, or have a function for each kind of client"
ENTERED = "`client` is entered with `with` here, which kwik's client does not support"
LEAVE_OUT = "leave the `with` out: the fixture starts and stops the application"
WITHOUT = "in 2.0 `client` is an `httpx2.AsyncClient`, which has no `{}` that can be used like this"
OF_LOOP = "leave it out: the client runs in the event loop of the test"
OF_LIFESPAN = "leave it out: the fixture starts and stops the application"
INSTEAD = {
    "app_state": (
        "put what the requests read there on `client.app.state`, and have the application read it from "
        "`request.app.state` in the place of `request.state`; take it away at the end of the test"
    ),
    "async_backend": OF_LOOP,
    "backend": OF_LOOP,
    "close": "leave it out: the fixture closes the client",
    "lifespan": OF_LIFESPAN,
    "portal": (
        "`await` the coroutine itself, as `await function(...)` in the place of `client.portal.call(function, ...)`, "
        "in an `async def` test or fixture, and call a function that is no coroutine function without `await`: the "
        "client runs in the event loop of the test"
    ),
    "stream": "enter it with `async with`, and read the response with `await response.aread()` or `aiter_lines()`",
    "wait_shutdown": OF_LIFESPAN,
    "wait_startup": OF_LIFESPAN,
    "websocket_connect": (
        "write `with TestClient(client.app).websocket_connect(...)`, with the one of `fastapi.testclient`: the "
        "application has the sessions of the test there too. The end of the block cancels the route, and a statement "
        "that is cut off breaks the connection of the test: receive what the route sends last before that. What "
        "`session` holds is not read again after it, so `await session.refresh(x)` before the test reads `x`"
    ),
}
NAMED = "`{}` is named here and not called: in 2.0 a call of it gives a coroutine, and nothing shows what awaits that"
AWAIT_THERE = "`await` what it gives where it is called"
BY_NAME = "a method of `client` is looked up by its name here: in 2.0 those that send a request give a coroutine"
AWAIT_CALL = "`await` the call of what this gives, or use `await client.request(method, url)`"
GIVEN = "`{}` is {} here, and nothing shows what is done with it: in 2.0 its requests are coroutines"
IN_CONTAINER = "put in a container"
IN_LAMBDA = "what a lambda or comprehension gives"
IN_ATTRIBUTE = "kept in an attribute of an object that is not known"
TO_CALL = "given to `{}`"
CHECK_REQUESTS = "check that the requests that are made with it from there are awaited"


_Leaving = tuple["Site[libcst.BaseExpression]", str]
"""An expression, and where its value goes."""


class ClientUses:
    """Reads what the tests of a converted project do with clients."""

    def __init__(self, analysis: Analysis, graph: FixtureGraph) -> None:
        """Read the tests of ``analysis``; what is a patch is left to ``Patches``."""
        self._analysis, self._symbols = analysis, analysis.facts.symbols
        self._graph, self._patches = graph, analysis.patches
        self._clients = graph.clients
        self._awaited = analysis.facts.graph.code.awaited
        self.made_by_hand = {
            one.function.name: one
            for one in graph.replacing_kwik
            if one.name == names.CLIENT and one.function is not None
        }
        """The fixtures in the place of ``client``, by their function."""
        self._registered = analysis.facts.roots.unfollowed
        """The registrations that the analysis reports, as it does not know what they are given."""
        self._hooks = ClientHooks(analysis, graph)
        self._mixed: set[tuple[str, str]] = set()
        """What has an entry because it is kwik's client for some callers only, by the function that uses it."""

    def read(self, module: str, code: Code) -> Iterator[Finding]:
        """Yield the findings of a module of the tests, whose code is ``code``."""
        yield from (*self._made(code), *self._without_settings(code))
        code, analysis, symbols = self._without_covered(code), self._analysis, self._symbols
        threads = [site for site in code.calls if site.node in self._clients.threads]
        inside = m.Name() | m.Attribute() | m.Call()
        listening = analysis.listeners.replaced.calls
        told = {node for one in (*listening, *(site.node for site in threads)) for node in m.findall(one, inside)}
        # The analysis rewrites the thread of what it knows by itself, or reports it: by the call or by the function.
        known = analysis.reported | analysis.offload_sites.keys()
        for site in threads:
            given = [arg.value for arg in site.node.args if isinstance(arg.value, libcst.Name | libcst.Attribute)]
            if known.isdisjoint(site_of(node, module, symbols) for node in (site.node, *given)):
                yield Finding("CV061", site.node, IN_THREADS, CONCURRENTLY)
        yield from (*self._entered(code), *self._hooks.read(code))
        said = set[tuple[int, str]]()
        for finding in (*self._called(code), *self._read(code), *self._given(code)):
            place = site_of(finding.node, module, symbols)
            is_told = finding.node in told or any(is_inside(place, one) for one in self._registered)
            if not is_told and (place.line, finding.message) not in said:
                said.add((place.line, finding.message))
                yield finding

    def _without_covered(self, code: Code) -> Code:
        """Return the code without that of the tests and listeners whose finding comes before what they do with it."""
        analysis = self._analysis

        def is_open(site: Site[libcst.BaseExpression]) -> bool:
            return not (analysis.is_in_left_test(site.caller) or analysis.listeners.replaced.has(site))

        return Code(
            calls=[site for site in code.calls if is_open(site)],
            reads=[site for site in code.reads if is_open(site)],
            entered=[site for site in code.entered if is_open(site)],
            named=[one for one in code.named if is_open(one[0])],
            stored=[one for one in code.stored if is_open(one[1])],
        )

    def _is_client(self, node: libcst.BaseExpression, scope: Scope) -> bool:
        return self._clients.is_client(node, scope)

    def _is_client_for_some_only(self, node: libcst.BaseExpression, scope: Scope) -> bool:
        return self._clients.is_client_for_some(node, scope) and not self._is_client(node, scope)

    def _made(self, code: Code) -> Iterator[Finding]:
        """Yield the clients that are made by hand and stay."""
        own = self._analysis.own_apps
        sockets = self._for_sockets(code)
        for site in code.calls:
            name = self._symbols.resolve(site.node.func, site.scope) or ""
            is_client = any(self._symbols.is_subclass(name, cls) for cls in names.TEST_CLIENTS)
            if not is_client or site.caller in self._clients.removed or site.node in sockets:
                continue
            raises = argument(site.node, 2, "raise_server_exceptions")
            is_quiet = raises is not None and m.matches(raises, m.Name("False"))
            if (fixture := self.made_by_hand.get(site.caller)) is not None:
                is_for_one = scope_of(fixture) == FUNCTION
                message, fix = (IN_PLACE, TAKE_KWIKS) if is_for_one else (FOR_SEVERAL, TAKE_ONE_EACH)
                yield Finding("CV061", site.node, message.format(site.caller), fix + WITHOUT_RAISING * is_quiet)
            elif self._clients.is_for_tested_app(site.node, site.scope):
                yield Finding("CV061", site.node, BY_HAND, OF_TESTED + WITHOUT_RAISING * is_quiet)
            else:
                fix = OF_OTHER.format(WITH_LIFESPAN * (site.node in own.started)) + WITHOUT_RAISING * is_quiet
                if own.may_stay(site):
                    yield Finding("CV061", site.node, BY_HAND, f"{LEAVE_OWN}{fix}", "review")
                else:
                    yield Finding("CV061", site.node, BY_HAND, fix)

    def _for_sockets(self, code: Code) -> set[libcst.BaseExpression]:
        """Return each ``TestClient(client.app)`` that only opens a websocket, as the entry for that says."""
        found = [(m.extract(site.node.func, OPENS_SOCKET), site.scope) for site in code.calls]
        nodes = [(cast("dict[str, libcst.BaseExpression]", one), scope) for one, scope in found if one is not None]
        return {one["made"] for one, scope in nodes if self._is_client(one["client"], scope)}

    def _without_settings(self, code: Code) -> Iterator[Finding]:
        """Yield the clients that send requests as a user, and get no settings to sign its tokens with."""
        symbols, started = self._symbols, self._analysis.own_apps.started
        made_here = {
            site.node for site in code.calls if symbols.resolve(site.node.func, site.scope) in names.TEST_CLIENTS
        }
        for site in code.calls:
            call, cls = site.node, symbols.canonical(symbols.resolve(site.node.func, site.scope) or "")
            wrapped, settings = argument(call, 0, "client"), argument(call, 1, "settings")
            is_given = any(arg.star for arg in call.args) or not (settings is None or is_none(settings))
            if wrapped is None or is_given or not symbols.is_subclass(cls, names.IDENTITY_CLIENT):
                continue
            is_told = isinstance(wrapped, libcst.Call) and wrapped in made_here  # the entry of that client is there
            is_own = symbols.find_method(cls, "__init__") in symbols.functions
            if not is_told and not is_own and not self._clients.has_settings(wrapped, site.scope, started):
                yield Finding("CV023", call, WITHOUT_SETTINGS, GIVE_SETTINGS)

    def _entered(self, code: Code) -> Iterator[Finding]:
        for site in code.entered:
            if site.node not in self._awaited and self._is_client(site.node, site.scope):
                yield Finding("CV061", site.node, ENTERED, LEAVE_OUT)

    def _called(self, code: Code) -> Iterator[Finding]:
        """Yield the calls of members that kwik's client does not have, or that are looked up by name."""
        outer = {site.node.func: site for site in code.calls if isinstance(site.node.func, libcst.Call)}
        for site in code.calls:
            call, func, by_name = site.node, site.node.func, outer.get(site.node)
            if call in self._awaited or (by_name is not None and self._is_awaited(by_name)):
                continue
            if call in self._clients.mixed:
                # ``x.get(...)``, or ``getattr(x, "get")(...)``.
                holder = func.value if isinstance(func, libcst.Attribute) else cast("libcst.Call", func).args[0].value
                yield from self._for_some(site, holder)
            elif isinstance(func, libcst.Attribute) and func.attr.value in names.CLIENT_WITHOUT:
                yield from self._without(site, func)
            elif call not in self._patches.settled and self._clients.method_named(call, site.scope):
                yield Finding("CV011", call, BY_NAME, AWAIT_CALL)

    def _is_awaited(self, site: Site[libcst.Call]) -> bool:
        """Tell whether a call is awaited, now or once the project is converted, or is one of the requests."""
        place = site_of(site.node, site.module, self._symbols)
        is_request = site.node in self._clients.requests or place in self._analysis.await_sites
        return is_request or site.node in self._awaited

    def _for_some(self, site: Site[libcst.BaseExpression], client: libcst.BaseExpression) -> Iterator[Finding]:
        """Yield the finding for what is kwik's client for some callers only, once in a function."""
        key = (site.caller, code_of(client))
        if key not in self._mixed:
            self._mixed.add(key)
            yield Finding("CV061", site.node, MIXED.format(key[1]), SEPARATE)

    def _without(self, site: Site[libcst.BaseExpression], node: libcst.Attribute) -> Iterator[Finding]:
        """Yield the finding for a member that kwik's client lacks, also of what is one for some callers only."""
        name = node.attr.value
        if self._is_client(node.value, site.scope):
            yield Finding("CV061", node, WITHOUT.format(name), INSTEAD[name])
        elif self._is_client_for_some_only(node.value, site.scope):
            yield from self._for_some(site, node.value)

    def _read(self, code: Code) -> Iterator[Finding]:
        """Yield the methods of a client that are named and not called."""
        for site in code.reads:
            holder, method = site.node.value, site.node.attr.value
            if method in names.CLIENT_WITHOUT:
                yield from self._without(site, site.node)
            elif self._clients.method_named(site.node, site.scope):
                place = site_of(site.node, site.module, self._symbols)
                if site.node not in self._patches.settled and place not in self._analysis.reported:
                    yield Finding("CV011", site.node, NAMED.format(code_of(site.node)), AWAIT_THERE)
            elif method in names.CLIENT_COROUTINES | {EVENT_HOOKS} and self._is_client_for_some_only(
                holder, site.scope
            ):
                yield from self._for_some(site, holder)

    def _given(self, code: Code) -> Iterator[Finding]:
        """Yield the places that give the client to something that is not followed."""
        for site, where in (*self._leaving(code), *self._unpacked(code), *self._kept(code)):
            node, scope = site.node, site.scope
            if self._clients.has_client(node, scope):
                yield Finding("CV011", node, GIVEN.format(code_of(node), where), CHECK_REQUESTS)
            elif self._clients.is_client_for_some(node, scope):
                yield from self._for_some(site, node)

    def _leaving(self, code: Code) -> Iterator[_Leaving]:
        """Yield the names that a container gets, or that something gets which is not followed."""
        for site, use, call in code.named:
            where = None
            # Few items are clients, and it takes long to ask where an item goes.
            if use == "item" and self._may_be_client(site) and not self._is_taken_apart(site):
                where = IN_CONTAINER
            elif use == "value" and site.within:
                where = IN_LAMBDA
            elif call is not None and not self._is_followed(call, site.scope):
                where = TO_CALL.format(code_of(call.func))
            if where is not None:
                yield site, where

    def _may_be_client(self, site: Site[libcst.BaseExpression]) -> bool:
        clients, node, scope = self._clients, site.node, site.scope
        return clients.has_client(node, scope) or clients.is_client_for_some(node, scope)

    @staticmethod
    def _unpacked(code: Code) -> Iterator[_Leaving]:
        """Yield what a call gets with a star, which is not followed into any function."""
        for site in code.calls:
            starred = (arg.value for arg in site.node.args if arg.star == "*")
            yield from ((replace(site, node=node), TO_CALL.format(code_of(site.node.func))) for node in starred)

    def _kept(self, code: Code) -> Iterator[_Leaving]:
        """Yield what is kept in an item, or in an attribute of an object that is not known."""
        for target, site in code.stored:
            holder = target.value if isinstance(target, libcst.Attribute | libcst.Subscript) else None
            if holder is None or isinstance(site.node, libcst.Tuple):
                continue  # the items of a tuple are looked at themselves
            if isinstance(target, libcst.Subscript) or self._symbols.type_of(holder, site.scope) is None:
                where = IN_ATTRIBUTE if isinstance(target, libcst.Attribute) else IN_CONTAINER
                yield site, where

    def _is_taken_apart(self, site: Site[libcst.BaseExpression]) -> bool:
        """
        Tell whether an item is one of a tuple that the graph of the fixtures follows to where it is unpacked.

        So it is in what a variable gets or a function gives, and in an argument of a function of the project. What is
        done there with the tuple as a whole has a finding itself.
        """
        parents = self._symbols.index.modules[site.module].wrapper.resolve(ParentNodeProvider)
        node, path = cast("libcst.CSTNode", site.node), list[int]()
        while isinstance(element := parents[node], libcst.Element) and isinstance(parents[element], libcst.Tuple):
            node = parents[element]
            path.insert(0, node.elements.index(element))
        is_taken = False
        match parents[node]:
            case libcst.Assign(targets=targets):
                is_taken = all(self._takes(target.target, path, site.scope) for target in targets)
            case libcst.AnnAssign(target=target):
                is_taken = self._takes(target, path, site.scope)
            case libcst.Return():
                is_taken = True
            case libcst.Yield():
                is_taken = isinstance(site.owner, FunctionInfo) and site.owner.pytest_role == "fixture"
            case libcst.Arg(star="") as arg:
                func = cast("libcst.Call", parents[arg]).func
                is_taken = bool(self._symbols.functions_behind(func, site.scope))
        return is_taken and bool(path) and not m.findall(node, m.StarredElement())

    def _takes(self, target: libcst.BaseExpression, path: Sequence[int], scope: Scope) -> bool:
        """Tell whether the item of a tuple goes to a variable, or an attribute of a known object, or stays in it."""
        if isinstance(target, libcst.Tuple | libcst.List):
            is_plain = path and not m.findall(target, m.StarredElement())
            return bool(is_plain) and self._takes(target.elements[path[0]].value, path[1:], scope)
        if isinstance(target, libcst.Attribute):
            return self._symbols.type_of(target.value, scope) is not None
        return isinstance(target, libcst.Name)

    def _is_followed(self, call: libcst.Call, scope: Scope) -> bool:
        """
        Tell whether what a call is given is followed into it, or cannot be used there for a request.

        The code of the application is not read for clients.
        """
        symbols, name = self._symbols, self._symbols.resolve(call.func, scope) or ""
        if self._patches.is_patch(call, scope) or name.startswith(FOLLOWED) or name in names.GIVE_THEIR_ARGUMENT:
            return True
        functions = {info.name for info in symbols.functions_behind(call.func, scope)}
        if not functions:
            functions = {symbols.find_method(cls, "__init__") for cls in symbols.classes_named(call.func, scope)}
        modules = {symbols.functions[name].module for name in functions if name in symbols.functions}
        return bool(modules) and modules <= self._clients.code.keys()
