"""
The clients of the tests: which expression is kwik's, what sends its requests, and which fixtures only make one by hand.

In 2.0 the fixture ``client`` gives an async client. An expression is that client when every value it may have comes
from the fixture, or when it is annotated as one, never because of its name (``Clients.is_client``);
``client.sibling(...)`` is another one. A fixture of the project called ``client`` is ``removed``, so that the tests get
kwik's, when all it does is to make for each test a ``TestClient`` of the application of the fixture ``kwik_app``. One
with another name stays: a test may have both, each with its own headers and cookies.

The ``requests`` are the calls that give a coroutine; the analysis treats them like the calls of any coroutine of kwik.
Those that run in a thread are none of them: the client has to stay in the event loop, so the test is reported.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, NamedTuple, cast

import libcst
import libcst.matchers as m

from kwik_migrate.convert import names
from kwik_migrate.convert.callables import Thing
from kwik_migrate.convert.given_hooks import GivenHooks
from kwik_migrate.convert.inference import argument
from kwik_migrate.convert.mentions import names_taken
from kwik_migrate.convert.scopes import Assigned, Received
from kwik_migrate.convert.sites import Code, Site
from kwik_migrate.convert.sync_objects import value_behind

if TYPE_CHECKING:
    from collections.abc import Container, Iterable, Iterator, Mapping, Sequence

    from kwik_migrate.convert.inference import FixtureAt
    from kwik_migrate.convert.scopes import RawFunction, Scope
    from kwik_migrate.convert.symbols import SymbolIndex
    from kwik_migrate.convert.tests_graph import _Reader
    from kwik_migrate.report import Severity

FUNCTION = "function"
"""The scope of a fixture that is made anew for each test, as kwik's client is."""
AS_A_USER = "_as"
"""How the methods of ``IdentityAwareTestClient`` that send a request end."""
GETATTR = "builtins.getattr"
EXECUTOR_METHODS = names.THREAD_CONSUMER_METHODS | {"map"}
"""The methods of an executor that call in another thread what they are given."""
USED = m.Name() | m.Attribute() | m.Call()
"""What names a function, or calls one."""
MADE = m.SaveMatchedNode(m.Call(), "client")
GIVES_CLIENT = m.SimpleStatementLine([m.Return(MADE) | m.Expr(m.Yield(MADE))])
ENTERS_CLIENT = m.With(
    [m.WithItem(MADE, m.AsName(m.SaveMatchedNode(m.Name(), "entered")))],
    m.IndentedBlock([m.SimpleStatementLine([m.Expr(m.Yield(m.SaveMatchedNode(m.Name(), "given")))])]),
)
"""The statements that are all of a fixture which only makes a client."""
SET_UP_BY_CLIENT = frozenset({names.KWIK_APP, "session", "engine", "settings"})
"""The fixtures that a client of the project may request without a difference: kwik's client needs them too."""


class Finding(NamedTuple):
    """An entry to make at a node of the tests."""

    code: str
    node: libcst.CSTNode
    message: str
    fix: str
    severity: Severity | None = None
    """What the entry has in the place of that of its code."""


class Clients:
    """
    Finds the clients in the tests of a project, and what is done with them.

    ``replacing`` has the fixtures in the place of those of kwik, None for tests that do not have these at all, and
    ``unresolved`` the calls that lead to nothing known by themselves, by the module of the tests.
    """

    def __init__(
        self,
        symbols: SymbolIndex,
        reader: _Reader,
        code: Code,
        replacing: Sequence[FixtureAt] | None,
        unresolved: Mapping[str, Sequence[Site[libcst.Call]]],
    ) -> None:
        """Read the tests; ``reader`` knows from then on what the calls of a client give."""
        self._symbols, self._reader, self._all = symbols, reader, code
        self.cls = symbols.manifest.fixtures[names.CLIENT].value_type
        """The class of kwik's client in 2.0, as the API table has it."""
        self._sibling = Thing("made", self.cls)
        """What ``client.sibling(...)`` gives."""
        self.code = _by_module(code, unresolved)
        """The code of each module of the tests, without the calls in quoted annotations."""
        self.requests: dict[libcst.Call, str] = {}
        """The requests of kwik's client, and of the one that sends them as a user: each with the coroutine it calls."""
        self.mixed: set[libcst.Call] = set()
        """The requests of what is kwik's client for some callers of a function, and something else for others."""
        self.threads: set[libcst.Call] = set()
        """The calls that start a thread, or give work to one, which sends requests of kwik's client."""
        self.hooks = GivenHooks(symbols, self)
        self.for_client = frozenset[libcst.CSTNode]()
        """The functions that kwik's client gets as hooks, or for its portal, and the calls in a lambda there."""
        self.removed: set[str] = set()
        """The functions of the fixtures in the place of ``client`` that kwik's own replaces."""
        self._find_plain(replacing or ())
        calls = [site for found in self.code.values() for site in found.calls]
        reader.known = {site.node: self.cls for site in calls if self._makes_sibling(site)}
        for module, sites in unresolved.items():
            self._find_requests(self.code[module].calls, sites)
        self.responses = {call for call, target in self.requests.items() if self._gives_response(target)}
        """The calls that send a request and give its response, those that are known without the fixtures included."""
        self.responses |= {site.node for site in calls if self._is_as_a_user(site)}
        reader.known |= dict.fromkeys(self.responses, names.RESPONSE)
        self.for_client = frozenset(node for site in calls for node in self._given_to_portal(site))
        self.for_client |= {node for found in self.code.values() for node in self._given_as_hooks(found)}

    def _given_as_hooks(self, code: Code) -> Iterator[libcst.CSTNode]:
        """Yield what names or calls something in the hooks of the client, also behind a variable."""
        for hook, scope in (one for _, given in self.hooks.read(code) for one in given):
            yield from m.findall(hook, USED)
            if isinstance(hook, libcst.Name):
                yield from m.findall(value_behind(hook, scope, self._symbols), USED)

    def _given_to_portal(self, site: Site[libcst.Call]) -> Iterator[libcst.CSTNode]:
        """Yield what names or calls something in the first argument of ``client.portal.call(function)``."""
        match site.node:
            case libcst.Call(
                func=libcst.Attribute(value=libcst.Attribute(value=client, attr=libcst.Name(value="portal"))),
                args=[given, *_],
            ) if self.is_client(client, site.scope):
                yield from m.findall(given.value, USED)

    # -- what is kwik's client ---------------------------------------------------------------------------------

    def is_client(self, expression: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether an expression is kwik's client, whatever the callers of the function around it are."""
        found = self._are_clients(expression, scope)
        return (bool(found) and all(found)) or self._symbols.type_of(expression, scope) == self.cls

    def is_client_for_some(self, expression: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether an expression is kwik's client for some callers of the function around it at least."""
        return any(self._are_clients(expression, scope))

    def is_any_client(self, expression: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether an expression is kwik's client, or the one that sends its requests as a user."""
        return self.is_client(expression, scope) or bool(self._classes_as_a_user(expression, scope))

    def has_client(self, expression: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether an expression is a client, or a tuple that has one in it, however deep."""
        pending, seen = [(expression, scope)], set[libcst.BaseExpression]()
        while pending:
            part, at = pending.pop()
            if part in seen:
                continue
            seen.add(part)
            if self.is_any_client(part, at):
                return True
            pending += self._reader.parts_behind(part, at)
        return False

    def has_settings(
        self, expression: libcst.BaseExpression, scope: Scope, started: Container[libcst.BaseExpression]
    ) -> bool:
        """
        Tell whether the application of a client has the settings of kwik, for what sends requests as a user.

        That of kwik's client has, and so may one that is ``started`` by a ``with``: that runs the lifespan.
        """
        if self.is_client(expression, scope) or self.is_client_for_some(expression, scope):
            return True
        made = self.made_behind(expression, scope)
        return any(one in started or self.is_for_tested_app(one, scope) for one in made)

    def made_behind(self, expression: libcst.BaseExpression, scope: Scope) -> set[libcst.Call]:
        """Return the calls of libraries that make the object an expression may be."""
        return self._reader.made_behind(expression, scope)

    def _classes_as_a_user(self, expression: libcst.BaseExpression, scope: Scope) -> set[str]:
        """Return the classes of an expression that is an ``IdentityAwareTestClient``, none for any other."""
        things = self._reader.read(expression, scope)
        if any(one.kind == "unknown" for one in things):
            # An item of a tuple is found only while the value of a fixture stands for itself.
            behind = self._reader.values_behind(expression, scope)
            things = [thing for one in behind for thing in self._given_by_fixture(one)]
        is_one = all(
            one.kind in {"instance", "made"} and self._symbols.is_subclass(one.name, names.IDENTITY_CLIENT)
            for one in things
        )
        return {one.name for one in things} if is_one else set()

    def _given_by_fixture(self, thing: Thing) -> list[Thing]:
        """Return what a fixture of the project gives when a thing stands for one, and otherwise the thing itself."""
        fixture = self._reader.found[thing.name] if thing.kind == "fixture" else None
        return [thing] if fixture is None or fixture.function is None else self._reader.given_by(fixture.function)

    def _are_clients(self, expression: libcst.BaseExpression, scope: Scope) -> list[bool]:
        """Return for each value of an expression whether it is kwik's client."""
        return [
            thing == self._sibling
            or (thing.kind == "fixture" and self._is_client_fixture(self._reader.found[thing.name]))
            for thing in self._reader.values_behind(expression, scope)
        ]

    def _is_client_fixture(self, fixture: FixtureAt | None) -> bool:
        """Tell whether a fixture is kwik's client, or gives way to it, or gives a sibling of it."""
        if fixture is None or fixture.function is None:
            return fixture is not None and fixture.kwik == names.CLIENT
        raw = fixture.function
        given = [self._reader.values_behind(value, raw.scope) for value in raw.yielded or raw.returned]
        return raw.name in self.removed or (bool(given) and all(things == [self._sibling] for things in given))

    def is_response(self, expression: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether an expression is what a request of kwik's client gives."""
        found = self._reader.values_behind(expression, scope)
        return bool(found) and all(one == Thing("made", names.RESPONSE) for one in found)

    def _makes_sibling(self, site: Site[libcst.Call]) -> bool:
        """Tell whether a call is ``client.sibling(...)``, which gives another client of the same application."""
        func = site.node.func
        is_named = isinstance(func, libcst.Attribute) and func.attr.value == "sibling"
        return is_named and self.is_client(cast("libcst.Attribute", func).value, site.scope)

    # -- clients that are made by hand -------------------------------------------------------------------------

    def _find_plain(self, replacing: Sequence[FixtureAt]) -> None:
        """Find the fixtures that do what kwik's client does, or less, and that no code uses in another way."""
        places: dict[RawFunction, list[FixtureAt]] = {}
        for fixture in self._symbols.project_fixtures():
            if fixture.function is not None:
                places.setdefault(fixture.function, []).append(fixture)
        overrides = {one.function for one in replacing if one.name == names.CLIENT}
        plain = {
            raw.name: raw
            for raw, found in places.items()
            if raw in overrides and len(found) == 1 and self._is_plain(raw, found[0]) and self._is_not_named(raw)
        }
        self.removed |= plain.keys()
        while left := {name for name in self.removed if not self._gives_way(plain[name])}:
            self.removed -= left

    def _is_plain(self, raw: RawFunction, fixture: FixtureAt) -> bool:
        """Tell whether a fixture only makes a client of the application for each test, with nothing else set."""
        node = raw.node
        if fixture.keywords.keys() - {"name", "scope"} or scope_of(fixture) != FUNCTION or len(node.decorators) != 1:
            return False
        requested = {param.name.value for _, param in raw.parameters}
        if node.asynchronous is not None or not requested <= SET_UP_BY_CLIENT:
            return False
        made = _client_made(node)
        if made is None or self._symbols.resolve(made.func, raw.scope) not in names.TEST_CLIENTS:
            return False
        return len(made.args) == 1 and self.is_for_tested_app(made, raw.scope)

    def is_for_tested_app(self, made: libcst.Call, scope: Scope) -> bool:
        """Tell whether a call makes a client of ``kwik_app.app``, for the fixture of that name."""
        app = argument(made, 0, "app")
        return app is not None and self._is_of_kwik_app(app, scope)

    def _is_of_kwik_app(self, app: libcst.BaseExpression, scope: Scope) -> bool:
        if not isinstance(app, libcst.Attribute) or app.attr.value != "app":
            return False
        fixtures = self._reader.fixtures_behind(app.value, scope)
        return bool(fixtures) and all(
            one is not None and names.KWIK_APP in {one.kwik, one.name if one.kwik is None else None} for one in fixtures
        )

    def is_app_of_client(self, app: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether an expression is ``kwik_app.app`` or ``client.app``, or a name that may stand for it."""
        pending, seen = [(app, scope)], set[libcst.BaseExpression]()
        for node, at in pending:  # it grows
            if self._is_of_kwik_app(node, at):
                return True
            if isinstance(node, libcst.Attribute) and node.attr.value == "app" and self.is_client(node.value, at):
                return True
            if not isinstance(node, libcst.Name) or node in seen:
                continue
            seen.add(node)
            _, bindings = self._symbols.possible_bindings(node.value, at)
            pending += [(one.value, one.scope) for one in bindings if isinstance(one, Assigned) and one.value]
            received = [one for one in bindings if isinstance(one, Received)]
            pending += [given for one in received for given in self._reader.passed(one.function, one.position)]
            functions = [one.function for one in self._reader.fixtures_behind(node, at) if one and one.function]
            pending += [(value, raw.scope) for raw in functions for value in (*raw.yielded, *raw.returned)]
        return False

    def _is_not_named(self, raw: RawFunction) -> bool:
        """Tell whether a fixture is one of a module, whose name no other module imports or reads."""
        taken = names_taken(self._symbols).get(raw.scope.module, ())
        return raw.enclosing.kind == "module" and raw.node.name.value not in taken

    def _gives_way(self, raw: RawFunction) -> bool:
        """Tell whether the tests that see a fixture get kwik's client once it is gone."""
        return all(
            one is not None and (one.kwik == names.CLIENT or (one.function and one.function.name in self.removed))
            for one in self._symbols.fixtures_filling(raw, names.CLIENT)
        )

    # -- the requests ------------------------------------------------------------------------------------------

    def _find_requests(self, calls: Sequence[Site[libcst.Call]], unresolved: Sequence[Site[libcst.Call]]) -> None:
        """Find the calls in a module that send a request, and what sends some from another thread."""
        starts = [site for site in calls if self._starts_thread(site)]
        run_by: dict[object, Site[libcst.Call]] = {}
        """What starts a thread, by the functions and lambdas that run in it."""
        for site in starts:
            for given in _given_functions(site.node):
                if isinstance(given, libcst.Lambda):
                    run_by[given] = site
                else:
                    behind = self._symbols.functions_behind(given, site.scope)
                    run_by |= {info.name: site for info in behind if not self._all.is_bound(given)}
        for site in unresolved:
            target = self._request(site)
            if target is None:
                continue
            start = next((run_by[one] for one in (*reversed(site.within), site.caller) if one in run_by), None)
            if start is None:
                self.requests[site.node] = target
            else:
                self.threads.add(start.node)
        for site in starts:
            if site.node not in self.threads and self._names_client(site):
                self.threads.add(site.node)

    def _request(self, site: Site[libcst.Call]) -> str | None:
        """Return the coroutine that a call of a client gives, and note a call of what is one for some callers only."""
        target = self.method_named(site.node.func, site.scope)
        if target is None and self._is_request_for_some(site.node.func, site.scope):
            self.mixed.add(site.node)
        return target

    def is_request(self, expression: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether an expression names a method that sends a request, of what is a client for some callers."""
        return self.method_named(expression, scope) is not None or self._is_request_for_some(expression, scope)

    def _is_request_for_some(self, expression: libcst.BaseExpression, scope: Scope) -> bool:
        holder, method = self._looked_up(expression, scope) or (None, None)
        return holder is not None and method in names.CLIENT_COROUTINES and self.is_client_for_some(holder, scope)

    def method_named(self, expression: libcst.BaseExpression, scope: Scope) -> str | None:
        """
        Return the coroutine that a call of an expression gives, when it names a method of a client.

        A name that ``getattr`` gets and that is not a literal stands for a request: the others are not called.
        """
        looked_up = self._looked_up(expression, scope)
        if looked_up is None:
            return None
        holder, method = looked_up
        if method in names.CLIENT_COROUTINES | {None} and self.is_client(holder, scope):
            return f"{self.cls}.{method or 'request'}"
        method, is_coroutine = method or f"get{AS_A_USER}", self._symbols.manifest.is_coroutine
        if not is_coroutine(f"{names.IDENTITY_CLIENT}.{method}"):
            return None
        targets = {self._symbols.find_method(cls, method) for cls in self._classes_as_a_user(holder, scope)}
        target = targets.pop() if len(targets) == 1 else None
        return target if target is not None and is_coroutine(target) else None

    def _looked_up(
        self, expression: libcst.BaseExpression, scope: Scope
    ) -> tuple[libcst.BaseExpression, str | None] | None:
        """Return the object and the name of ``x.name`` or ``getattr(x, "name")``: None for one that is not literal."""
        match expression:
            case libcst.Attribute(value=holder, attr=libcst.Name(value=name)):
                return holder, name
            case libcst.Call(func=func, args=[libcst.Arg(value=holder), libcst.Arg(value=given)]):
                if self._symbols.resolve(func, scope) == GETATTR:
                    return holder, str(given.evaluated_value) if isinstance(given, libcst.SimpleString) else None
        return None

    def _is_as_a_user(self, site: Site[libcst.Call]) -> bool:
        """Tell whether a call sends a request as a user, by the type of its object."""
        func = site.node.func
        if not isinstance(func, libcst.Attribute) or not func.attr.value.endswith(AS_A_USER):
            return False
        name = self._symbols.canonical(self._symbols.resolve(func, site.scope) or "")
        return name.startswith(f"{names.IDENTITY_CLIENT}.")

    def _gives_response(self, target: str) -> bool:
        """Tell whether a coroutine of a client sends a request and gives its response."""
        return target.startswith(f"{self.cls}.") or target.endswith(AS_A_USER)

    # -- threads -----------------------------------------------------------------------------------------------

    def _starts_thread(self, site: Site[libcst.Call]) -> bool:
        """Tell whether a call gives work to a thread; a method does by its name, as that of an executor."""
        func = site.node.func
        is_method = isinstance(func, libcst.Attribute) and func.attr.value in EXECUTOR_METHODS
        return is_method or self._symbols.resolve(func, site.scope) in names.THREAD_CONSUMERS | names.THREAD_OFFLOADS

    def _names_client(self, site: Site[libcst.Call]) -> bool:
        """Tell whether a client, or a method of it, is given to a thread."""
        return any(
            isinstance(node, libcst.Name | libcst.Attribute)
            and not self._all.is_bound(node)
            and self.is_any_client(node, site.scope)
            for arg in site.node.args
            for node in m.findall(arg.value, m.Name() | m.Attribute())
        )


def _by_module(code: Code, modules: Iterable[str]) -> dict[str, Code]:
    """Return the code of each of some modules."""
    found = {module: Code() for module in modules}
    for name in ("calls", "reads", "entered", "named", "stored"):
        for one in getattr(code, name):
            site = one if isinstance(one, Site) else next(part for part in one if isinstance(part, Site))
            if site.module in found and not site.is_quoted:
                getattr(found[site.module], name).append(one)
    return found


def scope_of(fixture: FixtureAt) -> str | None:
    """Return the scope of a fixture, None when it is not a literal."""
    scope = fixture.keywords.get("scope")
    if scope is None:
        return FUNCTION
    return str(scope.evaluated_value) if isinstance(scope, libcst.SimpleString) else None


def _client_made(node: libcst.FunctionDef) -> libcst.Call | None:
    """Return the call whose result is all that a fixture gives: returned, yielded, or entered and then yielded."""
    lines = node.body.body[int(node.get_docstring() is not None) :]
    made = m.extract(lines[0], GIVES_CLIENT | ENTERS_CLIENT) if len(lines) == 1 else None
    entered, given = (cast("libcst.Name | None", (made or {}).get(name)) for name in ("entered", "given"))
    is_given = entered is None or (given is not None and entered.value == given.value)
    return cast("libcst.Call", made["client"]) if made is not None and is_given else None


def _given_functions(call: libcst.Call) -> Iterable[libcst.BaseExpression]:
    """Yield the names and lambdas among the arguments of a call, also inside ``partial``."""
    for arg in call.args:
        value = arg.value
        while isinstance(value, libcst.Call) and value.args:
            value = value.args[0].value
        if isinstance(value, libcst.Lambda | libcst.Name | libcst.Attribute):
            yield value
