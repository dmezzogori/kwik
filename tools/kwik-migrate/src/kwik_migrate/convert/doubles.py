"""
The mocks and fakes of the tests, in the place of a session or an object of the project.

``Service(Mock())`` works as long as nothing awaits what the mock gives. Once ``Service`` awaits ``session.flush()``, a
mock without a coroutine of that name fails there, and so does an object of a class of the tests with a plain ``flush``.
A mock is reported once, for the first test that has it, and so is a class whose objects are such fakes:

- where a coroutine of kwik gets it as its session or context, an application as its ``seed_db`` or store, or a function
  or class that awaits one of its methods: also in a context or a ``SimpleNamespace``, which a function of the tests may
  make, through an attribute that the constructor sets, through the functions that it is passed on to, and through
  ``partial`` or a call that runs the function in a thread. Two things do not count, since they do not run: a
  coroutine that the test patches, and a method of another mock in the same call;
- where it takes the place of an object with coroutines, because a test patches that, assigns it to an attribute of an
  object of the project, or overrides a dependency.

A mock has the coroutines of its ``spec``, and those that a test sets, as in ``session.flush = AsyncMock()`` or
``Mock(flush=AsyncMock())``; one that raises an exception as its ``side_effect`` needs no coroutine. A mock in the place
of a class gives another one, which needs them itself, whatever ``spec`` the first has. What an ``AsyncMock`` returns is
one too: a test that sets a method of the result of a mock that becomes one, also through a variable, is reported as
well. The magic methods of an ``AsyncMock`` are plain ones.

Not seen are what ``configure_mock`` sets, a fake whose plain ``begin()`` the code enters with ``async with``, and an
object that is neither a mock nor of a class of the tests, as ``SimpleNamespace(commit=lambda: None)``. A mock that a
function gives, as in ``load(lambda: session)`` or ``load(Mock(return_value=session))``, is seen where ``load`` calls
that function and uses or passes on the result, and not where it enters that with ``with``. Nor is a mock
that a function gives in the place of a dependency of the application for a session of its own.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from functools import cached_property
from itertools import takewhile
from typing import TYPE_CHECKING, cast

import libcst
import libcst.matchers as m

from kwik_migrate.convert import names
from kwik_migrate.convert.called import find_called
from kwik_migrate.convert.codes import entry
from kwik_migrate.convert.entered_mocks import entered_mocks
from kwik_migrate.convert.held_reads import as_assigned
from kwik_migrate.convert.inference import argument, without_subscript
from kwik_migrate.convert.patches import (
    AUTOSPECS,
    CHAINED,
    MANY,
    MOCKS,
    PLAIN_MOCKS,
    is_exception,
    listed,
)
from kwik_migrate.convert.resolve import Resolved, resolve_call
from kwik_migrate.convert.scopes import Assigned, Entered, RawFunction, Received
from kwik_migrate.convert.sites import Code
from kwik_migrate.convert.task_shapes import site_of
from kwik_migrate.convert.tests_graph import graph_of

if TYPE_CHECKING:
    from collections.abc import Container, Iterable, Iterator, Sequence

    from kwik_migrate.convert.analysis import Analysis
    from kwik_migrate.convert.config import Config
    from kwik_migrate.convert.scopes import Binding, Scope
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.report import Entry

GIVEN_MOCK = "in 2.0 {0}, and the mock that is given here as `{1}` has no coroutine for that"
GIVEN_FAKE = "in 2.0 {0}, and the `{2}` that is given here as `{1}` has a plain function for that"
AWAITS = "`{}` awaits {}"
METHODS = "methods of `{}`"
MOCK_IN_PLACE = "`{0}` has coroutines in 2.0, and the mock in its place has none for {1}"
FAKE_IN_PLACE = "`{0}` has coroutines in 2.0, and the `{2}` in its place has a plain function for {1}"
UNKNOWN = "`{}` has coroutines in 2.0 ({}), and nothing shows what takes its place"
SEED_GIVEN = (
    "in 2.0 `Kwik` awaits its `seed_db`, and raises a `TypeError` for the mock that is given here: it is no coroutine "
    "function"
)
STORE_GIVEN = (
    "in 2.0 `Kwik` awaits the methods of its `auth_session_store`, and raises a `TypeError` for the mock that is given "
    "here: they are no coroutine functions"
)
RESULT = (
    "`{}` is a coroutine function in 2.0, and its mock an `AsyncMock`. What that returns is one too, so a method that "
    "the test sets on it gives a coroutine"
)

GIVE_SPEC = (
    "give the mock the class whose place it takes as `spec=...`: what is a coroutine there is an `AsyncMock` then"
    f"{CHAINED}"
)
RETURN_SPEC = (
    "set its `return_value` to a mock with that class as `spec=...`, since what the mock of a class makes does not get "
    f"its `spec`: what is a coroutine there is an `AsyncMock` then{CHAINED}"
)
GIVE_SESSION = (
    ". For a session that class is `AsyncSession` of `sqlalchemy.ext.asyncio`; for a context, make a `Context` with a "
    "mock of one"
)
GIVE_FIXTURE = (
    "a method of a CRUD class does more with its session than a mock can: request the fixture `session`, or for a "
    "context `admin_context` when the class records who created a row, and `no_user_context` otherwise, or patch the "
    "method"
)
MAKE_ASYNC = "make it an `async def`, and so each other one that is a coroutine of what the class takes the place of"
CHECK_OBJECT = "make sure that a call of these gives a coroutine there too"
GIVE_ASYNC_MOCK = "give it an `AsyncMock`"
GIVE_STORE = "give the mock `spec=AuthSessionStore`, of `kwik.auth`: its methods are an `AsyncMock` each then"
GIVE_RESULT = "give the mock `return_value=MagicMock()` first, unless the code awaits that method in 2.0 too"
ANY = "*"
"""Stands for the methods of a session that a coroutine of kwik awaits."""
OF_KWIK = {"context": ("session", ANY), "session": (ANY,)}
"""What the coroutines of kwik await of their arguments."""
OPTIONAL = "revoke_user"
"""The method of a store that 2.0 does without: a mock whose ``spec`` lacks it lacks it too."""
OF_STORE = {
    "kwik.auth.service.open_session": "create",
    "kwik.auth.service.refresh_session": "get",
    "kwik.auth.service.require_active_session": "get",
    "kwik.auth.service.revoke_session": "revoke",
    "kwik.auth.service.revoke_user_sessions": OPTIONAL,
}
"""What those with a ``store`` for the sessions of users await of that, each its first."""
AS_A_USER = "_as"
"""How the names of the methods of the client for users end that send a request."""
GIVE_CLIENT = "give the mock `spec=httpx2.AsyncClient`"
CONTEXT_FIELDS = ("session", "user")
NAMESPACE = "types.SimpleNamespace"
"""What takes the place of a context in some tests."""
RETURNED = "return_value"
OF_MOCKS = frozenset({RETURNED, names.SIDE_EFFECT, "called", "call_count", "call_args", "call_args_list"})
ASSERTS, MAGIC = "assert_", "__"
"""How the methods start that a mock has of its own, and those that an ``AsyncMock`` has as plain ones."""
NAMES = m.Name() | m.Call()
MAX_CALLS = 6
"""How many functions inside each other an object is followed through."""

Path = tuple[str, ...]
"""A name and attributes of it: ``self.session.flush`` is ``("self", "session", "flush")``."""
Callee = RawFunction | str
"""A function, or the name of a class whose constructor is called."""
Made = tuple[libcst.Call, "Scope"]
"""A call that makes an object, with the scope that evaluates it."""
Awaited = tuple[str, Path]
"""A function, and what it awaits: a path from the object that is followed."""


@dataclass(frozen=True)
class _Run:
    """What does not run in the place of what is read: the ``patched`` coroutines, and the methods of ``doubles``."""

    patched: Container[str]
    doubles: frozenset[Path]
    around: tuple[Callee, ...] = ()
    """The functions and classes that lead there."""


def report(analysis: Analysis, config: Config) -> list[Entry]:  # noqa: ARG001
    """Return an entry for each such object in the tests of a project."""
    doubles = _Doubles(analysis)
    return [*doubles.read(), *entered_mocks(analysis, doubles.is_outside)]


class _Doubles:
    """Finds these objects in the tests of a converted project."""

    def __init__(self, analysis: Analysis) -> None:
        self._analysis, self._graph, self._patches = analysis, graph_of(analysis), analysis.patches
        self._symbols = analysis.facts.symbols
        self._calls: dict[RawFunction, list[tuple[libcst.Call, str, set[str]]]] = {}
        self._reported: set[libcst.Call | str] = set()
        """The calls that make mocks, and the names of the classes of fakes."""
        self._entered: dict[RawFunction, tuple[libcst.Call, Scope]] = {}
        """The functions whose value was read last, each with the call: what that gives it is in its value."""

    def read(self) -> Iterator[Entry]:
        """Yield the entries, for all modules of the tests."""
        for code in self._graph.clients.code.values():
            for site in code.calls:
                # Where the test or the call has a finding, the mock has its own: once that is settled, what is called
                # is no new coroutine any more, and nothing is said of the mock.
                if self._analysis.is_in_left_test(site.caller) or site.caller not in self._analysis.facts.in_left_test:
                    yield from self._given_to(site, site.node)
                    started = [one.call for one in find_called([site], self._symbols) if one.runs is not None]
                    yield from (entry for call in started for entry in self._given_to(site, call))
            for node, site in (*((one.node, one) for one in code.reads), *((one.node.func, one) for one in code.calls)):
                for holder, path, at in self._parts_of(node, site):
                    yield from self._on_result(self._mocks(holder, at) if _is_of_result(path) else (), site)
        for site, text, coroutines, value, is_class in self._patches.objects:
            yield from self._in_place(site, text, coroutines, value, is_class=is_class)
        for call, (site, _) in self._patches.async_mocks.items():
            if any(_is_of_result(path) for path, _ in _set_by(call)):
                yield from self._on_result([(call, site.scope)], site)

    def is_outside(self, mock: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether a mock takes the place of something that stays as it is in 2.0, or is what such a mock gives."""
        while True:
            made = [call for call, _ in self._made(mock, scope)]
            if made and self._outside.issuperset(made):
                return True
            if not isinstance(mock, libcst.Attribute | libcst.Call):
                return False
            mock = mock.value if isinstance(mock, libcst.Attribute) else mock.func  # as of ``smtp().return_value``

    @cached_property
    def _outside(self) -> set[libcst.Call]:
        """The calls that put a mock in the place of such a thing, and those that make what these are given."""
        patches = self._patches.outside
        given = [(one, scope) for call, scope in patches for arg in call.args for one in m.findall(arg.value, NAMES)]
        made = (self._made(cast("libcst.BaseExpression", one), scope) for one, scope in given)
        return {call for call, _ in patches} | {call for calls in made for call, _ in calls}

    def _entry(self, site: Site[libcst.BaseExpression], message: str, fix: str) -> Entry:
        path, line = self._symbols.index.modules[site.module].path, self._symbols.span_of(site.module, site.node).line
        return entry("CV050", path, line, message, fix)

    # -- where they are ----------------------------------------------------------------------------------------

    def _given_to(self, site: Site[libcst.Call], call: libcst.Call) -> Iterator[Entry]:
        """Yield the entries for what a call gives to code of the project: ``site``, or what that runs in a thread."""
        for callee in self._callees(call, site.scope):
            given = self._given(call, callee)
            behind = {name: self._behind_function(value, site.scope) for name, value in given.items()}
            made = {
                name: [made for one, at in behind[name] or [(value, site.scope)] for made in self._made(one, at)]
                for name, value in given.items()
            }
            doubles = {name for name, calls in made.items() if any(self._is_double(*call) for call in calls)}
            for name, calls in made.items():
                if name in doubles or any(self._holds_double(*call) for call in calls):
                    others = frozenset((other,) for other in doubles - {name})
                    awaited = self._awaited(callee, name, _Run(self._patches.patched_in(site.caller), others))
                    if behind[name]:  # the mock is what a call of the function gives
                        awaited = {(by, chain[1:]) for by, chain in awaited if chain[:1] == (RETURNED,)}
                        name = f"{name}()"  # noqa: PLW2901
                    for lacking, fake in self._unfit(calls, sorted(awaited), site):
                        yield self._entry(site, *self._says(name, lacking, fake))
        yield from self._given_to_kwik(site, call)

    def _given_to_kwik(self, site: Site[libcst.Call], call: libcst.Call) -> Iterator[Entry]:
        """Yield the same for a coroutine of kwik that a test calls itself, or for what it gives an application."""
        symbols, seed = self._symbols, argument(call, None, "seed_db")
        store = argument(call, None, names.STORE_OPTION)
        if store is not None and symbols.is_subclass(symbols.resolve(call.func, site.scope) or "", names.KWIK):
            methods = [(names.KWIK, (method,)) for method in symbols.manifest.protocols.get(names.STORE_PROTOCOL, ())]
            mocks = [one for one in self._made(store, site.scope) if self._patches.class_of_mock(*one) in PLAIN_MOCKS]
            yield from (self._entry(site, STORE_GIVEN, GIVE_STORE) for _ in self._unfit(mocks, methods, site))
        if seed is not None and symbols.is_subclass(symbols.resolve(call.func, site.scope) or "", names.KWIK):
            for made, scope in self._made(seed, site.scope):
                if self._patches.class_of_mock(made, scope) in PLAIN_MOCKS and made not in self._reported:
                    self._reported.add(made)
                    yield self._entry(site, SEED_GIVEN, GIVE_ASYNC_MOCK)
        yield from self._given_to_client(site, call)
        found = resolve_call(call, module=site.module, function=site.owner, symbols=symbols, manifest=symbols.manifest)
        target = found.target if isinstance(found, Resolved) and found.kind == "kwik" else ""
        if not symbols.manifest.is_coroutine(target) or target in self._patches.patched_in(site.caller):
            return
        for name, chain in (OF_KWIK | ({"store": (OF_STORE[target],)} if target in OF_STORE else {})).items():
            value = argument(call, None, name)
            calls = [] if value is None else [*self._made(value, site.scope)]
            if any(self._is_double(*one) or self._holds_double(*one) for one in calls):
                for lacking, fake in self._unfit(calls, [(target, chain)], site):
                    yield self._entry(site, *self._says(name, lacking, fake))

    def _given_to_client(self, site: Site[libcst.Call], call: libcst.Call) -> Iterator[Entry]:
        """Yield the same for a client for users that a test makes around a mock, and sends a request with."""
        symbols, client = self._symbols, argument(call, 0, names.CLIENT)
        cls = symbols.resolve(call.func, site.scope) or ""
        calls = self._graph.clients.code[site.module].calls if symbols.is_subclass(cls, names.IDENTITY_CLIENT) else []
        sent = {one.node.func.attr.value for one in calls if one.caller == site.caller and _is_as_a_user(one.node)}
        for made, scope in self._made(client, site.scope) if client is not None and sent else ():
            method = min(sent).removesuffix(AS_A_USER)
            spec = argument(made, 0, "spec", "spec_set")
            is_right = spec is not None and symbols.resolve(spec, scope) not in names.TEST_CLIENTS
            is_right = is_right or self._is_set(made, scope, (method,), site) or made in self._reported
            if self._patches.class_of_mock(made, scope) in PLAIN_MOCKS and not is_right:
                self._reported.add(made)
                message, _ = self._says(names.CLIENT, [(names.IDENTITY_CLIENT, (method,))], "")
                yield self._entry(site, message, GIVE_CLIENT)

    def _says(self, name: str, lacking: Iterable[Awaited], fake: str) -> tuple[str, str]:
        """Return the message and the fix for an object that is given as ``name``."""
        awaits: dict[str, list[str]] = {}
        for function, chain in lacking:
            path = ".".join((name, *chain)).replace(f".{RETURNED}", "()")
            what = METHODS.format(path.removesuffix(f".{ANY}")) if path.endswith(ANY) else f"`{path}`"
            awaits.setdefault(function, []).append(what)
        says = listed([AWAITS.format(function, listed(what, "{}")) for function, what in awaits.items()], "{}")
        if fake:
            return GIVEN_FAKE.format(says, name, fake), MAKE_ASYNC
        methods = {chain[-1] if chain else "" for _, chain in lacking}
        spec = RETURN_SPEC if all(chain[:1] == (RETURNED,) for _, chain in lacking) else GIVE_SPEC
        fixes = [spec + GIVE_SESSION * (not methods.isdisjoint(self._of_sessions))] if methods != {ANY} else []
        return GIVEN_MOCK.format(says, name), "; ".join([*fixes, *([GIVE_FIXTURE] if ANY in methods else [])])

    def _in_place(
        self,
        site: Site[libcst.BaseExpression],
        text: str,
        coroutines: Sequence[str],
        value: libcst.BaseExpression,
        *,
        is_class: bool,
    ) -> Iterator[Entry]:
        """Yield the entries for what a test puts in the place of ``text``, an object or class with ``coroutines``."""
        if self._symbols.resolve(value, site.scope) in self._symbols.classes:
            value = libcst.Call(value)
        made = [*self._made(value, site.scope)]
        is_followed = any(call in self._patches.followed for call, _ in made)
        if is_followed or (not made and self._patches.has_coroutines(value, site)):
            return
        known = [self._patches.class_of_mock(*call) for call in made]
        if not known or any(name not in MOCKS and name not in self._symbols.classes for name in known):
            yield self._entry(site, UNKNOWN.format(text, listed(coroutines)), CHECK_OBJECT)
            return
        above, give = ((RETURNED,), RETURN_SPEC) if is_class and PLAIN_MOCKS.issuperset(known) else ((), GIVE_SPEC)
        for lacking, fake in self._unfit(made, [("", (*above, name)) for name in coroutines], site):
            message, fix = (FAKE_IN_PLACE, MAKE_ASYNC) if fake else (MOCK_IN_PLACE, give)
            yield self._entry(site, message.format(text, listed([path[-1] for _, path in lacking]), fake), fix)

    def _unfit(
        self, made: Iterable[Made], wanted: Sequence[Awaited], site: Site[libcst.BaseExpression]
    ) -> Iterator[tuple[list[Awaited], str]]:
        """
        Yield what each mock or fake without an entry yet lacks of ``wanted``, with the class of a fake.

        Where the object may be one of several, as under a name that is defined again, the same is said once.
        """
        said = set[tuple[str, tuple[Awaited, ...]]]()
        for call, scope in made:
            lacking: dict[str, list[Awaited]] = {}
            for one in wanted:
                if (fake := self._lacking(call, scope, one[1], site)) is not None:
                    lacking.setdefault(fake, []).append(one)
            for fake, found in lacking.items():
                if (made_by := fake or call) not in self._reported and (fake, (*found,)) not in said:
                    self._reported.add(made_by)
                    said.add((fake, (*found,)))
                    yield found, fake.rpartition(".")[2]

    def _on_result(self, mocks: Iterable[Made], site: Site[libcst.BaseExpression]) -> Iterator[Entry]:
        """Yield an entry for each ``AsyncMock`` among mocks that a test sets a method of the result of."""
        for call, scope in mocks:
            _, text = self._patches.async_mocks.get(call, (site, ""))
            is_said = any(path == (RETURNED,) for path, _, _ in self._set_on(call, scope, site))
            if text and not is_said and call not in self._reported:
                self._reported.add(call)
                yield self._entry(site, RESULT.format(text), GIVE_RESULT)

    # -- calls -------------------------------------------------------------------------------------------------

    def _callees(self, call: libcst.Call, scope: Scope) -> list[Callee]:
        """Return the functions and classes of the project that a call may run."""
        symbols = self._symbols
        found = [*symbols.definitions_of(self._graph.calls.get(call, ""))]
        found += symbols.definitions_behind(call.func, scope)
        return [*dict.fromkeys((*found, *symbols.classes_named(without_subscript(call.func), scope)))]

    def _constructor(self, cls: str) -> RawFunction | None:
        definitions = self._symbols.definitions_of(self._symbols.find_method(cls, "__init__") or "")
        return definitions[-1] if definitions else None

    def _given(self, call: libcst.Call, callee: Callee) -> dict[str, libcst.BaseExpression]:
        """Return the arguments of a call, by the name of the parameter that gets each."""
        function = self._constructor(callee) if isinstance(callee, str) else callee
        if function is None:
            parameters = [(place, name) for place, name in enumerate(self._symbols.declared_fields(str(callee)))]
        else:
            own = int(function.scope.owner is not None)
            parameters = [
                (-1 if kind == "keyword_only" else place, param.name.value)
                for place, (kind, param) in enumerate(function.parameters[own:])
                if not kind.startswith("var_")
            ]
        given = {name: argument(call, place, name) for place, name in parameters}
        return {name: value for name, value in given.items() if value is not None}

    def _field(self, call: libcst.Call, name: str, scope: Scope) -> libcst.BaseExpression | None:
        """Return the argument that an object keeps under a name: a context, a namespace, or one like a dataclass."""
        symbols = self._symbols
        cls = symbols.canonical(symbols.resolve(without_subscript(call.func), scope) or "")
        if cls == NAMESPACE:
            return argument(call, None, name)
        fields = CONTEXT_FIELDS if cls == names.CONTEXT else ()
        if cls in symbols.classes and self._constructor(cls) is None:
            fields = (*symbols.declared_fields(cls),)
        return argument(call, fields.index(name), name) if name in fields else None

    # -- what is awaited of an argument ------------------------------------------------------------------------

    def _awaited(self, callee: Callee, name: str, run: _Run) -> set[Awaited]:
        """Return what a callee awaits of what it gets as ``name``: a function itself, and a class in its methods."""
        if callee in run.around or len(run.around) == MAX_CALLS:
            return set()
        run = replace(run, around=(*run.around, callee))
        if isinstance(callee, RawFunction):
            return {(callee.name, chain) for _, chain in self._awaited_in(callee, (name,), run)}
        symbols, constructor = self._symbols, self._constructor(callee)
        found = set() if constructor is None else self._awaited_in(constructor, (name,), run)
        kept = {
            field: [one for one, _ in symbols.attribute_bindings(callee, field) if isinstance(one, Assigned)]
            for field in symbols.written_attributes(callee)
        }
        if constructor is None and callee in symbols.classes:
            scope = symbols.classes[callee].scope
            kept |= {field: [Assigned(libcst.Name(field), scope)] for field in symbols.declared_fields(callee)}
        others = {
            field
            for field, values in kept.items()
            if any(path[:1] in run.doubles for path in self._given_as(constructor, values, ()))
        }
        for method in symbols.defined_names(callee):
            for raw in symbols.definitions_of(symbols.find_method(callee, method) or ""):
                me = raw.scope.self_name or ""
                inside = replace(run, doubles=frozenset((me, field) for field in others))
                for field in kept.keys() - others:
                    for _, chain in self._awaited_in(raw, (me, field), inside):
                        paths = self._given_as(constructor, kept[field], chain)
                        found |= {(raw.name, path[1:]) for path in paths if path[0] == name}
        return found

    def _given_as(self, constructor: RawFunction | None, values: Iterable[Assigned], chain: Path) -> set[Path]:
        """Return where ``chain`` of what an attribute gets comes from, as paths from the arguments of a constructor."""
        found: set[Path] = set()
        for one in values:
            paths = [] if one.value is None else [*self._paths(one.value, chain, one.scope)]
            found.update(paths if constructor is None else self._through(constructor, one.scope, paths))
        return found

    def _through(self, constructor: RawFunction, scope: Scope, paths: list[Path]) -> Iterator[Path]:
        """Yield paths from the names in ``scope`` as paths from those of a constructor, which may call another one."""
        if constructor.scope is scope:
            yield from paths
        for call in constructor.constructor_calls:
            for base in self._symbols.definitions_behind(call.func, constructor.scope):
                given = self._given(call, base)
                for path in self._through(base, scope, paths) if base is not constructor else ():
                    if path[0] in given:
                        yield from self._paths(given[path[0]], path[1:], constructor.scope)

    def _awaited_in(self, function: RawFunction, path: Path, run: _Run) -> set[Awaited]:
        """
        Return what a function awaits of ``path``, or what it passes that to does.

        What it awaits of the result of a call of ``path`` begins with ``return_value``, as for a mock that is called.
        """
        found: set[Awaited] = set()
        scope, size = function.scope, len(path)
        for name, bindings in scope.bindings.items():
            values = [one.value for one in bindings if isinstance(one, Assigned)]
            if any(isinstance(value, libcst.Call) and _dotted(value.func) == path for value in values):
                found |= {(by, (RETURNED, *chain)) for by, chain in self._awaited_in(function, (name,), run)}
        for call, target, given in self._calls_in(function):
            called = _dotted(call.func) or _dotted_after_call(call.func, path)
            if any(called[: len(double)] == double for double in run.doubles):
                continue
            wanted = {(function.name, called)} if target else set()
            if path[0] in given and target not in run.patched:
                wanted |= self._passed_on(call, path, scope, run)
                for keyword, chain in OF_KWIK.items() if self._symbols.manifest.is_coroutine(target) else ():
                    if (value := argument(call, None, keyword)) is not None:
                        wanted.update((function.name, one) for one in self._paths(value, chain, scope))
            found |= {(by, one[size:]) for by, one in wanted if one[:size] == path}
        return found

    def _calls_in(self, function: RawFunction) -> list[tuple[libcst.Call, str, set[str]]]:
        """Return the calls in a function, each with what it awaits there, if it does, and the names it is given."""
        if function not in self._calls:
            calls = [one for one in m.findall(function.node.body, m.Call()) if isinstance(one, libcst.Call)]
            self._calls[function] = [
                (
                    call,
                    self._analysis.await_sites.get(site_of(call, function.scope.module, self._symbols), ""),
                    {name for arg in call.args for name in _names_in(arg.value)},
                )
                for call in calls
            ]
        return self._calls[function]

    def _passed_on(self, call: libcst.Call, path: Path, scope: Scope, run: _Run) -> set[Awaited]:
        """Return what the code that a call runs awaits of its arguments, as paths from the names in the call."""
        found = set[Awaited]()
        for callee in self._callees(call, scope):
            given = self._given(call, callee)
            others = frozenset(
                (name,)
                for name, value in given.items()
                if any(one[: len(double)] == double for one in self._paths(value, (), scope) for double in run.doubles)
            )
            for name, value in given.items():
                if path[0] in _names_in(value):
                    for by, chain in self._awaited(callee, name, replace(run, doubles=others)):
                        found.update((by, one) for one in self._paths(value, chain, scope))
        return found

    def _paths(self, value: libcst.BaseExpression, chain: Path, scope: Scope) -> Iterator[Path]:
        """Yield where ``chain`` of an expression comes from: ``session`` of ``Context(session=x)`` is ``x``."""
        match value:
            case libcst.Name() | libcst.Attribute():
                if path := _dotted(value):
                    yield (*path, *chain)
            case libcst.BooleanOperation(left=left, right=right) | libcst.IfExp(body=left, orelse=right):
                yield from self._paths(left, chain, scope)
                yield from self._paths(right, chain, scope)
            case libcst.Call():
                inner = self._field(value, chain[0], scope) if chain else None
                if inner is not None:
                    yield from self._paths(inner, chain[1:], scope)
                elif isinstance(value.func, libcst.Name):
                    yield (value.func.value, RETURNED, *chain)

    # -- the objects of the tests ------------------------------------------------------------------------------

    def _behind_function(self, value: libcst.BaseExpression, scope: Scope) -> list[tuple[libcst.BaseExpression, Scope]]:
        """Return what a call of a function gives, which is a lambda, one of the tests or a mock with that result."""
        if isinstance(value, libcst.Lambda):
            return [(value.body, scope)]
        if isinstance(value, libcst.Call):
            is_mock = self._patches.class_of_mock(value, scope) in PLAIN_MOCKS
            given = argument(value, None, RETURNED) if is_mock else None
            return [] if given is None else [(given, scope)]
        functions = self._symbols.definitions_behind(value, scope) if isinstance(value, libcst.Name) else ()
        tests = [raw for raw in functions if raw.scope.module in self._analysis.facts.test_modules]
        return [(given, raw.scope) for raw in tests if not raw.is_generator for given in raw.returned]

    def _made(self, value: libcst.BaseExpression, scope: Scope, depth: int = 0) -> Iterator[Made]:
        """Yield the calls that make what an expression gives, through variables, attributes, functions and fixtures."""
        if depth > MANY:
            return
        following: list[tuple[libcst.BaseExpression, Scope]] = []
        if isinstance(value, libcst.Call):
            following = self._returned(value, scope)
            if not following:
                yield value, scope
        elif isinstance(value, libcst.Name | libcst.Attribute):
            following = [*self._assigned(value, scope)] or [*self._given_by_fixtures(value, scope)]
        if isinstance(value, libcst.Attribute) and not following:
            for call, evaluated in self._made(value.value, scope, depth + 1):
                if self._patches.class_of_mock(call, evaluated) in MOCKS:
                    yield call, evaluated  # each attribute of a mock is one
                elif (inner := self._field(call, value.attr.value, evaluated)) is not None:
                    following.append((inner, evaluated))
        for one in following:
            yield from self._made(*one, depth + 1)

    def _returned(self, call: libcst.Call, scope: Scope) -> list[tuple[libcst.BaseExpression, Scope]]:
        """Return what a call gives, when a function of the project does or it is ``patch(...).start()``."""
        match call.func:
            case libcst.Attribute(value=patch, attr=libcst.Name(value="start")):
                return [(patch, scope)]
        if call in self._patches.given:
            return [self._patches.given[call]]
        functions = self._symbols.definitions_behind(call.func, scope)
        self._entered |= dict.fromkeys(functions, (call, scope))
        return [(given, raw.scope) for raw in functions for given in raw.yielded or raw.returned]

    def _assigned(
        self, node: libcst.Name | libcst.Attribute, scope: Scope
    ) -> Iterator[tuple[libcst.BaseExpression, Scope]]:
        """Yield the values that a variable or an attribute of a known object gets."""
        symbols = self._symbols
        bindings: list[Binding] = []
        if isinstance(node, libcst.Name):
            found = [*map(as_assigned, symbols.possible_bindings(node.value, scope)[1])]
            bindings += self._last(node, scope, found)
        elif (holder := symbols.type_of(node.value, scope)) is not None:
            bindings += (as_assigned(one) for one, _ in symbols.attribute_bindings(holder, node.attr.value))
        for one in bindings:
            match one:
                case Assigned(value=value, scope=at) | Entered(context=value, scope=at) if value is not None:
                    yield value, at
                case Received(function=function, position=position):
                    call = self._patches.injected(function, position)
                    if call is not None:
                        yield call, function.enclosing
                    elif function in self._entered:
                        helper, at = self._entered[function]
                        name = function.parameters[position][1].name.value
                        yield from ((given, at) for one, given in self._given(helper, function).items() if one == name)

    def _last(self, name: libcst.Name, scope: Scope, bindings: Sequence[Binding]) -> Sequence[Binding]:
        """Return the last binding of a name before the place that reads it; all where they are not in the same code."""
        found = [
            (site_of(value, scope.module, self._symbols), one)
            for one in bindings
            if isinstance(one, Assigned | Entered) and one.scope is scope
            if (value := one.value if isinstance(one, Assigned) else one.context) is not None
        ]
        if len(found) < len(bindings) or len(found) < 2:  # noqa: PLR2004
            return bindings
        at = site_of(name, scope.module, self._symbols)
        before = [(place, one) for place, one in found if place < at]
        return [max(before, key=lambda one: one[0])[1]] if before else bindings

    def _parts_of(
        self, node: libcst.BaseExpression, site: Site[libcst.BaseExpression], depth: int = 0
    ) -> Iterator[tuple[libcst.BaseExpression, Path, Site[libcst.BaseExpression]]]:
        """Yield what an attribute is one of, as ``_parts`` does, also through variables: ``a = b.c`` for ``a.d``."""
        for holder, path in _parts(node):
            yield holder, path, site
            name = holder.value if isinstance(holder, libcst.Name) and depth < MANY else ""
            bindings = self._symbols.possible_bindings(name, site.scope)[1] if name else ()
            for one in self._last(cast("libcst.Name", holder), site.scope, bindings) if name else ():
                if isinstance(one, Assigned) and one.value not in {None, node}:
                    for above, inner, at in self._parts_of(one.value, replace(site, scope=one.scope), depth + 1):
                        yield above, (*inner, *path), at

    def _mocks(self, node: libcst.BaseExpression, site: Site[libcst.BaseExpression]) -> list[Made]:
        """Return the calls that make what an expression is in a test, also when a patch puts that there."""
        patched = self._patches.mock_at(node, site)
        return [*self._made(node, site.scope)] if patched is None else [(patched, site.scope)]

    def _given_by_fixtures(
        self, node: libcst.Name | libcst.Attribute, scope: Scope
    ) -> Iterator[tuple[libcst.BaseExpression, Scope]]:
        """Yield the values of the fixtures behind an expression: one in the place of kwik's has a finding itself."""
        overriding = self._graph.overriding
        for fixture in self._graph.behind(node, scope):
            if fixture is not None and fixture.function is not None and fixture.function not in overriding:
                for raw in self._symbols.definitions_of(fixture.function):
                    yield from ((one, raw.scope) for one in (raw.yielded if raw.is_generator else raw.returned))

    def _is_double(self, call: libcst.Call, scope: Scope) -> bool:
        """Tell whether a call makes a mock, or an object of a class of the tests."""
        name = self._patches.class_of_mock(call, scope)
        info = self._symbols.classes.get(name or "")
        return name in MOCKS or (info is not None and info.module in self._analysis.facts.test_modules)

    def _holds_double(self, call: libcst.Call, scope: Scope) -> bool:
        """Tell whether a call gives one to the object that it makes."""
        return any(self._is_double(*made) for arg in call.args for made in self._made(arg.value, scope))

    def _lacking(
        self, value: libcst.BaseExpression, scope: Scope, chain: Path, site: Site[libcst.BaseExpression]
    ) -> str | None:
        """Return the class that has a plain function for a coroutine, empty for a mock, None when nothing shows it."""
        for call, evaluated in self._made(value, scope):
            name, found = self._patches.class_of_mock(call, evaluated) or "", None
            if name in PLAIN_MOCKS | AUTOSPECS:
                spec = argument(call, 0, "spec", "spec_set")
                found = None if spec is not None and self._is_async(spec, evaluated, chain) else ""
            elif chain and (inner := self._field(call, chain[0], evaluated)) is not None:
                found = self._lacking(inner, evaluated, chain[1:], site)
            elif name in self._symbols.classes:
                found = self._lacking_in(name, chain, site)
            if found is not None and not self._is_set(call, evaluated, chain, site):
                return found
        return None

    def _is_set(self, call: libcst.Call, scope: Scope, chain: Path, site: Site[libcst.BaseExpression]) -> bool:
        """Tell whether a test gives an object a coroutine for a method, or something that has it, or makes it raise."""
        for path, value, evaluated in self._set_on(call, scope, site):
            above, place = path[:-1], len(path) - 1
            is_called = above == chain[:place] and chain[place : place + 1] in {(), (RETURNED,)}
            if is_called and path[-1] == names.SIDE_EFFECT and is_exception(value, evaluated, self._symbols):
                return True
            rest = chain[len(path) :]
            if len(path) <= len(chain) and all(one in {name, ANY} for name, one in zip(path, chain, strict=False)):
                is_kept = self._lacking(value, evaluated, rest, site) is None
                if is_kept if rest else self._patches.kind_of(value, evaluated) == "async":
                    return True
        return False

    def _set_on(
        self, call: libcst.Call, scope: Scope, site: Site[libcst.BaseExpression]
    ) -> Iterator[tuple[Path, libcst.BaseExpression, Scope]]:
        """Yield what an object gets for its attributes: in the call that makes it, beside that, and in the test."""
        yield from ((path, value, scope) for path, value in _set_by(call))
        for module in dict.fromkeys((scope.module, site.module)):
            for target, stored in self._graph.clients.code.get(module, Code()).stored:
                parts = _parts(target) if stored.scope in (scope, site.scope) else ()
                found = [path for holder, path in parts if any(one is call for one, _ in self._mocks(holder, stored))]
                for path in found:
                    # A mock stands for each of its attributes, but ``x.y.return_value`` is what ``y`` returns.
                    if path[0] not in {RETURNED, names.SIDE_EFFECT} or path is found[-1]:
                        yield path, stored.node, stored.scope

    def _is_async(self, spec: libcst.BaseExpression, scope: Scope, chain: Path) -> bool:
        """Tell whether a mock with a ``spec`` has a coroutine for a method, or can do without that."""
        symbols = self._symbols
        cls = symbols.type_of(spec, scope) or symbols.canonical(symbols.resolve(spec, scope) or "")
        if any(symbols.is_subclass(cls, one) for one in names.ASYNC_CLASSES.values()):
            return True
        if len(chain) != 1:
            return False
        method = symbols.find_method(cls, chain[0]) or ""
        if not method and chain[0] == OPTIONAL and cls in symbols.classes:
            return True
        is_own = method in symbols.functions and self._patches.is_coroutine(method)  # also of an earlier run
        is_known = is_own or symbols.manifest.is_coroutine(f"{cls}.{chain[0]}")
        return is_known or chain[0] in self._patches.coroutines_in(cls)

    def _lacking_in(self, cls: str, chain: Path, site: Site[libcst.BaseExpression]) -> str | None:
        """Return the class when its objects have a plain function for a method, or what an attribute of them lacks."""
        symbols = self._symbols
        method, *rest = chain or ("__call__",)
        if rest:
            values = [one for one, _ in symbols.attribute_bindings(cls, method) if isinstance(one, Assigned)]
            found = (self._lacking(one.value, one.scope, tuple(rest), site) for one in values if one.value is not None)
            return next((one for one in found if one is not None), None)
        defined = {symbols.find_method(cls, name) for name in (self._of_sessions if method == ANY else [method])}
        is_plain = any(name in symbols.functions and not self._patches.is_coroutine(name) for name in defined if name)
        return cls if is_plain else None

    @cached_property
    def _of_sessions(self) -> frozenset[str]:
        """The names of the methods of sessions, engines and connections that are coroutines."""
        methods = self._symbols.manifest.session_methods.items()
        return frozenset(name for (_, name), method in methods if method.awaitable)


def _set_by(call: libcst.Call) -> Iterator[tuple[Path, libcst.BaseExpression]]:
    """Yield what the call that makes a mock sets on it, with the path of each: by keywords, or in ``**{"a.b": 1}``."""
    for arg in call.args:
        if arg.keyword is not None:
            yield (arg.keyword.value,), arg.value
        for item in arg.value.elements if arg.star and isinstance(arg.value, libcst.Dict) else ():
            if isinstance(item, libcst.DictElement) and isinstance(item.key, libcst.SimpleString):
                yield tuple(str(item.key.evaluated_value).split(".")), item.value


def _is_as_a_user(call: libcst.Call) -> bool:
    """Tell whether a call is that of a method such as ``get_as``, by its name."""
    name = call.func.attr.value if isinstance(call.func, libcst.Attribute) else ""
    return name.endswith(AS_A_USER) and name.removesuffix(AS_A_USER) in names.CLIENT_COROUTINES


def _parts(node: libcst.BaseExpression) -> Iterator[tuple[libcst.BaseExpression, Path]]:
    """Yield what an attribute is one of, each with the path from there: for ``a.b.c``, ``a.b`` and then ``a``."""
    path: Path = ()
    while isinstance(node, libcst.Attribute):
        path, node = (node.attr.value, *path), node.value
        yield node, path


def _is_of_result(path: Path) -> bool:
    """
    Tell whether an attribute of a mock is about a call of what that returns, or of a method of it.

    What comes from a magic method is as it was.
    """
    path = (*takewhile(lambda one: not one.startswith(MAGIC), path),)
    return len(path) > 1 and path[0] == RETURNED and (path[-1] in OF_MOCKS or path[-1].startswith(ASSERTS))


def _dotted(node: libcst.BaseExpression) -> Path:
    """Return the path of a dotted name, an empty one for anything else."""
    *_, (first, path) = ((node, ()), *_parts(node))
    return (first.value, *path) if isinstance(first, libcst.Name) else ()


def _dotted_after_call(node: libcst.BaseExpression, path: Path) -> Path:
    """Return the path of ``make().session.flush``, when ``path`` is that of ``make``, an empty one for others."""
    for holder, rest in _parts(node):
        if isinstance(holder, libcst.Call) and _dotted(holder.func) == path:
            return (*path, RETURNED, *rest)
    return ()


def _names_in(node: libcst.CSTNode) -> set[str]:
    return {one.value for one in m.findall(node, m.Name()) if isinstance(one, libcst.Name)}
