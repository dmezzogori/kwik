"""
The fixtures of pytest: which one a test gets, what it gives, and what becomes async through it.

A fixture that reaches a coroutine becomes ``async def``, as every function that a test or pytest runs. What requests it
gets the value, since pytest awaits it before the test starts, also for a test that stays ``def``. A function that a
fixture gives is another matter: whoever calls it gets the coroutine. ``FixtureGraph`` finds these calls, which the
analysis then treats like any other (``fixpoint.FixtureCalls``).

**Which fixture a request gets** is decided by ``Inference.fixtures_filling``, as pytest does: the class of the test
and its bases, its module, the ``conftest.py`` of its directory and of those above, up to the root of the project, and
the plugins, of which the last one that pytest loads wins: those of the project and kwik's own. A fixture that is
requested by another one is looked up from the tests that lead to it, so there may be several, and None stands for one
that is not known.

**For what comes after** (the calls, mocks and clients of tests), ``graph_of(analysis)`` gives the graph with the
fixtures as they are once the project is converted:

- ``behind(expression, scope)``: the fixtures whose value an expression is, none when it may be anything else.
  ``client.get("/")`` is a call of kwik's client when each of them has ``kwik == "client"``. What is followed:

  - variables, attributes that a fixture of the class sets, helpers that a test gives the value to, and
    ``request.getfixturevalue`` with a literal name;
  - what a function gives that a fixture of the project returns: ``make_client("ann")`` is what ``_make`` returns;
  - a fixture of the project that returns or yields what another one gives, and nothing else: that other one is the
    answer, whatever is done with the value before, as in ``client.headers.update(...)`` and ``return client``. One that
    makes something of it, as in ``return Wrapped(client)``, is the answer itself;
  - the parts of a tuple that is written out where it is made: with ``return client, user`` in ``auth``, both
    ``c, u = auth`` and ``auth[0]`` lead to ``client``.
- ``filling(function, name)``: the fixtures that ``name`` may be for a test or fixture, requested or not.
- ``requests(function)``: the names of the fixtures that pytest sets up for it, before those that these request.
- ``awaits(fixture)``: whether pytest awaits something to set a fixture up, which ``getfixturevalue`` cannot do in a
  test that is ``async def``, unless the test requests it by a parameter as well.
- ``fixtures``: all of them, by name; ``Fixture`` says what is known of each.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from functools import cached_property
from itertools import count
from typing import TYPE_CHECKING, cast

import libcst
import libcst.matchers as m
from libcst.helpers import get_full_name_for_node

from kwik_migrate.convert import names
from kwik_migrate.convert.brackets import PRIMARIES
from kwik_migrate.convert.callables import UNKNOWN, CallableReader, Passing, Thing
from kwik_migrate.convert.calls import CallGraph, ValueReference
from kwik_migrate.convert.clients import Clients
from kwik_migrate.convert.codes import entry
from kwik_migrate.convert.fixpoint import FixtureCalls, callers_in, nearest
from kwik_migrate.convert.inference import argument
from kwik_migrate.convert.models import Models
from kwik_migrate.convert.origins import ASYNC_CLASSES
from kwik_migrate.convert.resolve import Resolved, is_transparent, resolve_call
from kwik_migrate.convert.scopes import GET_FIXTURE, LOCALS, Assigned, Derived, Entered, Received
from kwik_migrate.convert.tables import Tables
from kwik_migrate.convert.tables import Thing as Taken
from kwik_migrate.convert.transform import Hook
from kwik_migrate.convert.values import Handed, State

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
    from pathlib import Path

    from kwik_migrate.convert.analysis import Analysis
    from kwik_migrate.convert.callables import _Frame
    from kwik_migrate.convert.config import Config
    from kwik_migrate.convert.inference import FixtureAt
    from kwik_migrate.convert.manifest import FixtureSpec, FixtureUse, Manifest
    from kwik_migrate.convert.scopes import Binding, RawFunction, Scope
    from kwik_migrate.convert.sites import Site, Use
    from kwik_migrate.convert.symbols import SymbolIndex
    from kwik_migrate.convert.transform import ModuleContext
    from kwik_migrate.convert.values import Value
    from kwik_migrate.report import Entry

KEEPING = frozenset(f"builtins.{name}" for name in ("classmethod", "dict", "setattr", "staticmethod"))
"""The functions of Python that keep what they are given, or give it back in another object; the others look at it."""
KEEPERS = frozenset({"setattr", "setitem", "append", "add", "insert", "extend", "update", "setdefault"})
"""The functions and methods that put what they are given into an object or a container."""
SESSION = "session"
"""The fixture of kwik that its client takes the connection from."""
ENGINE = "engine"
SCHEMA = "kwik_schema"
"""The fixture of kwik that creates the tables, which ``engine`` did before 2.0."""
CREATE_ALL = "create_all"
DEPENDENCY = "dependency"
"""The attribute of ``Depends(...)`` with the function that it was given."""
MARKER = Thing("made", "fastapi.Depends")
"""What stands for a ``Depends(...)`` while its function is looked for."""


@dataclass(frozen=True)
class Fixture:
    """
    A fixture, as what requests it sees it.

    ``name`` is the one it is requested by. ``function`` is its function in the project, None for one of kwik and where
    it is not known. ``kwik`` is the name in the API table of the fixture of kwik that it is.

    pytest awaits an ``is_async`` one. ``use`` says what a test does with the value to get a ``value_type``: nothing,
    call it and await the result (``await_call``), or enter it with ``async with``. The type is None when it is not
    known; for a fixture of the project it is that of the source, where ``Session`` may stand for an ``AsyncSession``.
    """

    name: str
    function: str | None
    kwik: str | None = None
    is_async: bool = False
    use: FixtureUse = "value"
    value_type: str | None = None


@dataclass(frozen=True)
class FixtureGraph(FixtureCalls):
    """The fixtures of a project, and what its tests do with them; see the module for what reads it."""

    fixtures: Mapping[str, tuple[Fixture, ...]] = field(default_factory=dict)
    """Each fixture by its names: those of the project, wherever pytest may find them, and those of kwik."""
    replacing_kwik: tuple[FixtureAt, ...] = ()
    """The fixtures of the project with the name of one of kwik, each function once."""
    clients: Clients = field(kw_only=True, repr=False, compare=False)
    """What the tests do with kwik's client."""
    task_calls: Mapping[libcst.Call, str] = field(default_factory=dict)
    """The calls in tests that run a task of Celery in its place, each with the coroutine that has its body."""
    with_runner: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    """The tests and fixtures that have to request ``task_runner``, each with the coroutines that need it."""
    _reader: _Reader = field(kw_only=True, repr=False, compare=False)

    @classmethod
    def build(cls, symbols: SymbolIndex, config: Config, manifest: Manifest) -> FixtureGraph:
        """Find the fixtures of a project and the calls of what they give."""
        return _Builder(symbols, config, manifest).build()

    def requests(self, function: str) -> list[str]:
        """
        Return the names of the fixtures that pytest sets up for a test or fixture because of it.

        For a test they are those that run without a request, by name, then those of ``usefixtures`` and its parameters.
        """
        return self._reader.requests(function)

    def filling(self, function: str, name: str) -> tuple[Fixture | None, ...]:
        """
        Return the fixtures that a test or fixture may get as ``name``; None stands for one that is not known.

        There are several when the tests that lead to a fixture have different ones.
        """
        symbols = self._reader.symbols
        raw = symbols.raw_functions[symbols.functions[function].scope]
        return tuple(dict.fromkeys(None if one is None else self._node(one) for one in self._reader.filling(raw, name)))

    def set_up_by(self, function: str) -> set[Fixture]:
        """Return the fixtures that pytest sets up for a test or fixture, with those that these request in turn."""
        return self._closure(function, self.requests(function))

    def set_up_for(self, name: str, function: str) -> set[Fixture]:
        """Return the fixtures that a request of ``name`` by a test or fixture sets up, but for the unknown ones."""
        return self._closure(function, [name])

    def _closure(self, function: str, requested: Iterable[str]) -> set[Fixture]:
        """
        Return the fixtures that some names stand for in a test or fixture, and all that these request.

        pytest looks each name up from the test, whatever requests it: only a fixture that requests the one whose place
        it takes gets another.
        """
        pending, found = [(name, function) for name in requested], set[Fixture]()
        while pending:
            name, asking = pending.pop()
            for one in self.filling(asking, name):
                if one is None or one in found:
                    continue
                found.add(one)
                others = names.KWIK_REQUESTS.get(one.kwik or "", ())
                others = others if one.function is None else self.requests(one.function)
                pending += [(other, function if other != one.name else one.function or function) for other in others]
        return found

    def behind(self, expression: libcst.BaseExpression, scope: Scope) -> tuple[Fixture | None, ...]:
        """Return the fixtures whose value ``expression`` is in ``scope``, none when it may be anything else."""
        found = self._reader.fixtures_behind(expression, scope)
        return tuple(dict.fromkeys(None if one is None else self._node(one) for one in found))

    def is_async_fixture(self, expression: libcst.BaseExpression, scope: Scope) -> bool:
        """
        Tell whether an expression is the async session or engine that a fixture gives, for certain.

        That is an async one of kwik, or any of the tests that gives such an object as it stands.
        """
        found = self.behind(expression, scope)
        return bool(found) and all(one is not None and self._gives_async_one(one) for one in found)

    def _gives_async_one(self, fixture: Fixture) -> bool:
        if fixture.kwik is not None:
            return fixture.is_async
        symbols, name = self._reader.symbols, fixture.function or ""
        value = symbols.origins.result(symbols.raw_functions[symbols.functions[name].scope])
        # Besides what it makes, it may give a session on the engine that it requests.
        is_requested = value.conditions <= {Handed(name)} and bool(self.leading_to_session(name))
        return value.state == State.ASYNC and (not value.conditions or is_requested)

    def is_request(self, expression: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether an expression in a test is a method of kwik's client that sends a request, for some callers."""
        return scope.module in self.clients.code and self.clients.is_request(expression, scope)

    def things(self, expression: libcst.BaseExpression, scope: Scope) -> list[Thing]:
        """Return everything an expression may stand for, also what a fixture gives; see ``callables.Thing``."""
        return self._reader.things(expression, scope)

    def awaits(self, fixture: Fixture) -> bool:
        """Tell whether a fixture, or one that it leads to, is async."""
        pending, seen = [fixture], {fixture}
        while pending:
            current = pending.pop()
            known = self._reader.symbols.manifest.fixtures
            of_kwik = {current.kwik, *_requested_by(current.kwik)} if current.kwik is not None else set()
            if current.is_async or any(name in known and known[name].is_async for name in of_kwik):
                return True
            names_ = [] if current.function is None else self.requests(current.function)
            following = {
                one for name in names_ for one in self.filling(current.function or "", name) if one is not None
            }
            pending += following - seen
            seen |= following
        return False

    def leading_to_session(self, function: str) -> Sequence[str]:
        """
        Return the fixtures through which a test or fixture may get an async session or engine, by their names.

        They are those that it asks for or, when none of these leads to one, those that run without that and keep
        something where the test may find it.
        """
        asked = list(dict.fromkeys(self._reader.asked_for(function)))
        found = [name for name in asked if self._leads(function, name)]
        others = [] if found else [name for name in self.requests(function) if name not in asked]
        return found or [name for name in others if self._keeps(function, name) and self._leads(function, name)]

    def _keeps(self, function: str, name: str) -> bool:
        """Tell whether a fixture assigns something to an attribute or an item, or puts a session into something."""
        keeping = self._reader.keeping
        return any(one is not None and one.function in keeping for one in self.filling(function, name))

    def _leads(self, function: str, name: str) -> bool:
        """Tell whether a fixture that is requested as ``name`` gives an async session, or gets one itself."""
        symbols = self._reader.symbols
        for fixture in self._behind(function, name):
            value_type = "" if fixture.kwik is None else symbols.manifest.fixtures[fixture.kwik].value_type
            own = fixture.function
            is_async = own is not None and _has_session(symbols.origins.result(own))
            if is_async or any(symbols.is_subclass(value_type, cls) for cls in (*ASYNC_CLASSES, names.CONTEXT)):
                return True
        return False

    def shares_session(self, function: str) -> bool:
        """
        Tell whether more than one function may use an async session of a test: the sync session is not for it then.

        That one has a connection of its own, and does not see what others write through the async one. They are the
        test and the fixtures that run for it. So one of these asks for two names that lead to a session, or there is a
        fixture of kwik that uses its session, as ``admin_context`` and ``client`` do.
        """
        pending = [function]
        for one in pending:  # it grows
            leading = 0
            for name in dict.fromkeys([*self.requests(one), *self._reader.asked_for(one)]):
                behind = list(self._behind(one, name))
                if any(fixture.kwik is not None and SESSION in _requested_by(fixture.kwik) for fixture in behind):
                    return True
                leading += name == SESSION or any(map(self._gives_session, behind))
                functions = dict.fromkeys(fixture.function.name for fixture in behind if fixture.function is not None)
                pending += [other for other in functions if other not in pending]
            if leading > 1:
                return True
        return False

    def is_without_tables(self, function: str, creating: Collection[str]) -> bool:
        """
        Tell whether a test or fixture asks for the engine of kwik itself, and gets nothing that creates the tables.

        ``creating`` has the functions of the project that do.
        """
        names_ = dict.fromkeys([*self.requests(function), *self._reader.asked_for(function)])
        symbols = self._reader.symbols
        raw = symbols.raw_functions[symbols.functions[function].scope]
        found = [one for name in names_ for one in self._reader.filling(raw, name)]
        if function in creating or not any(one is not None and one.kwik == ENGINE for one in found):
            return False
        if function in self.with_runner:
            return False  # ``task_runner`` is set up with the session, and so with the tables
        behind = [one for name in names_ for one in self._behind(function, name)]
        return not any(
            one.name == SCHEMA
            or (one.kwik is not None and SCHEMA in {one.kwik, *_requested_by(one.kwik)})
            or (one.function is not None and one.function.name in creating)
            for one in behind
        )

    def gets(self, function: str) -> set[str]:
        """Return the fixtures of the project that a test or fixture gets, also through others and those of kwik."""
        found: set[str] = set()
        for name in dict.fromkeys([*self.requests(function), *self._reader.asked_for(function)]):
            for fixture in self._behind(function, name):
                behind = () if fixture.kwik is None else _requested_by(fixture.kwik)
                others = [one for other in behind for one in self._behind(function, other)]
                found |= {one.function.name for one in (fixture, *others) if one.function is not None}
        return found

    def has_session(self, function: str) -> bool:
        """
        Tell whether a test or fixture, or a fixture that it leads to, asks for a session, or for a context with one.

        The fixtures of kwik that only make a row in it, or have a connection of their own, are none of these.
        """
        symbols, rows = self._reader.symbols, self._reader.symbols.manifest.fixtures
        return any(
            self._gives_session(one)
            or (one.kwik is not None and symbols.is_subclass(rows[one.kwik].value_type, names.CONTEXT))
            for name in dict.fromkeys([*self.requests(function), *self._reader.asked_for(function)])
            for one in self._behind(function, name)
        )

    def _gives_session(self, fixture: FixtureAt) -> bool:
        """Tell whether a fixture is the session of kwik, or gives an async one."""
        if fixture.kwik is not None or fixture.function is None:
            return fixture.kwik == SESSION
        value = self._reader.symbols.origins.result(fixture.function)
        return value.state == State.ASYNC and value.kind == names.SESSION

    def _behind(self, function: str, name: str) -> Iterator[FixtureAt]:
        """Yield the fixtures that a test or fixture may get as ``name``, and those that these ask for in turn."""
        symbols = self._reader.symbols
        pending, seen = [(symbols.raw_functions[symbols.functions[function].scope], name)], set[str]()
        for asking, requested in pending:  # it grows
            for fixture in filter(None, self._reader.filling(asking, requested)):
                yield fixture
                own = fixture.function
                if own is not None and own.name not in seen:
                    seen.add(own.name)
                    pending += [(own, one) for one in self._reader.asked_for(own.name)]

    def _node(self, fixture: FixtureAt) -> Fixture | None:
        """Return what the graph knows of a fixture: None when its function is not known."""
        function = None if fixture.function is None else fixture.function.name
        if function is None and fixture.kwik is None:
            return None
        nodes = self.fixtures.get(fixture.name, ())
        return next((node for node in nodes if (node.function, node.kwik) == (function, fixture.kwik)), None)

    def after(self, analysis: Analysis) -> FixtureGraph:
        """Return the graph with each fixture as it is once the project is converted."""
        converted = analysis.to_async | analysis.facts.asynchronous
        given: dict[str, list[str]] = {}
        for holder, function in self.given:
            given.setdefault(holder, []).append(function)

        def after(node: Fixture) -> Fixture:
            if node.function is None:
                return node
            is_callable = node.function in given and converted.issuperset(given[node.function])
            return replace(node, is_async=node.function in converted, use="await_call" if is_callable else "value")

        return replace(self, fixtures={name: tuple(map(after, nodes)) for name, nodes in self.fixtures.items()})


def graph_of(analysis: Analysis) -> FixtureGraph:
    """Return the graph of the fixtures that an analysis was made with, as they are once the project is converted."""
    return cast("FixtureGraph", analysis.facts.fixtures).after(analysis)


class _Reader(CallableReader):
    """
    Finds what expressions in tests stand for, through the fixtures that pytest gives them.

    What a fixture gives takes the place of the parameter that gets it, whatever its annotation says. A fixture of kwik
    that gives an async callable stands for itself, and so does any other one while ``fixtures_behind`` reads.
    """

    def __init__(self, symbols: SymbolIndex, graph: CallGraph) -> None:
        super().__init__(symbols, graph.code, graph.callers)
        self.symbols = symbols
        self.found: dict[str, FixtureAt | None] = {}
        """The fixtures met so far, by the name of the thing that stands for each."""
        self.is_through = False
        """Whether what was read last goes through a fixture."""
        self.asked: set[libcst.Call] = set()
        """The calls of ``getfixturevalue`` that give what was read last, those with a name that is not literal."""
        self.made: set[libcst.Call] = set()
        """The calls of libraries that make what was read last."""
        self.known: dict[libcst.Call, str] = {}
        """The calls that give a response of kwik's client, or another client, each with the class of that."""
        self._stops = False
        self._untyped: libcst.BaseExpression | None = None
        self._tuples: dict[str, tuple[libcst.Tuple, Scope, tuple[_Frame, ...]]] = {}
        """The tuples met so far, by the name of the thing that stands for each."""
        self._markers: list[tuple[libcst.BaseExpression, Scope, tuple[_Frame, ...]]] | None = None
        """What the ``Depends(...)`` were given that were met while one is looked for."""
        self._passing_on: dict[RawFunction, list[Thing]] = {}
        """What each fixture gives, where another fixture may be all it gives."""

    @cached_property
    def keeping(self) -> set[str]:
        """The functions that keep something: in an attribute or an item, or a session with a method of a container."""
        found = {site.caller for _, site in self._code.stored}
        found |= {raw.name for raw in self.symbols.raw_functions.values() if _unpacks_into_attribute(raw.node)}
        for site in self._code.calls:
            func = site.node.func
            method = func.attr if isinstance(func, libcst.Attribute) else func
            if isinstance(method, libcst.Name) and method.value in KEEPERS:
                values = (self.symbols.origins.value(arg.value, site.scope) for arg in site.node.args)
                found |= {site.caller} if any(map(_has_session, values)) else set()
        return found

    # -- which fixture -----------------------------------------------------------------------------------------

    def filling(self, function: RawFunction, name: str) -> Sequence[FixtureAt | None]:
        """Return the fixtures that ``name`` may be for a test or fixture, that of kwik when there is no other."""
        found = self.symbols.fixtures_filling(function, name)
        return found or [self.symbols.kwik_fixture_at(name, function)]

    def requests(self, function: str) -> list[str]:
        """Return the names of the fixtures that a test or fixture requests, or that run for it."""
        symbols = self.symbols
        info = symbols.functions[function]
        raw = symbols.raw_functions[info.scope]
        requested = symbols.fixture_parameters(raw)
        found = [parameter.name for parameter in info.parameters if parameter.name in requested]
        if info.pytest_role != "fixture" and symbols.is_run_by_pytest(raw):
            running = {one.name for one in symbols.project_fixtures() if one.is_autouse and symbols.reaches(one, raw)}
            found = [*sorted(running), *symbols.used_fixtures(raw), *found]
        return list(dict.fromkeys(found))

    def asked_for(self, function: str) -> Iterator[str]:
        """
        Yield the fixtures that a test or fixture names itself: by a parameter, a mark or ``getfixturevalue``.

        For a name that is not known there, the session of kwik stands.
        """
        symbols = self.symbols
        raw = symbols.raw_functions[symbols.functions[function].scope]
        requested = symbols.fixture_parameters(raw)
        yield from (param.name.value for _, param in raw.parameters if param.name.value in requested)
        yield from symbols.used_fixtures(raw) if symbols.functions[function].pytest_role != "fixture" else ()
        yield from (name for call in raw.asked for name in symbols.names_asked(raw, call) or [SESSION])

    # -- what expressions stand for ----------------------------------------------------------------------------

    def things(self, expression: libcst.BaseExpression, scope: Scope) -> list[Thing]:
        """Return everything an expression may stand for, and tell in ``is_through`` whether a fixture gives it."""
        self.is_through, self.asked = False, set()
        return self.read(expression, scope)

    def given_by(self, fixture: RawFunction) -> list[Thing]:
        """Return everything a fixture of the project may give."""
        return list(dict.fromkeys(self._given_by(fixture, set())))

    def fixtures_behind(self, expression: libcst.BaseExpression, scope: Scope) -> list[FixtureAt | None]:
        """Return the fixtures whose value an expression is, none when it may be anything else."""
        found = self.values_behind(expression, scope)
        return [self.found[thing.name] for thing in found] if all(one.kind == "fixture" for one in found) else []

    def values_behind(self, expression: libcst.BaseExpression, scope: Scope) -> list[Thing]:
        """Return everything an expression may stand for; the value of a fixture is one, whatever makes it."""
        self._stops = True
        try:
            return self.read(expression, scope)
        finally:
            self._stops = False

    def parts_behind(
        self, expression: libcst.BaseExpression, scope: Scope
    ) -> Iterator[tuple[libcst.BaseExpression, Scope]]:
        """Yield the items of the tuples that an expression may stand for, each with its scope."""
        things = self.values_behind(expression, scope)
        for thing in things:  # it grows
            fixture = self.found[thing.name] if thing.kind == "fixture" else None
            if fixture is not None and fixture.function is not None:
                things += [one for one in self._passed_on_by(fixture.function) if one not in things]
            if thing.kind == "tuple":
                tuple_, inside, _ = self._tuples[thing.name]
                yield from ((element.value, inside) for element in tuple_.elements)

    def made_behind(self, expression: libcst.BaseExpression, scope: Scope) -> set[libcst.Call]:
        """Return the calls of libraries that make the object an expression may be, whatever its annotation says."""
        self.made = set()
        known, self._passing_on = self._passing_on, {}  # a fixture that was read before would tell nothing
        self.fixtures_behind(expression, scope)
        self._passing_on = known
        return self.made

    def takes(self, function: RawFunction, passing: Passing, arg: libcst.Arg) -> bool:
        """Tell whether a function gets an argument of a call as one of its parameters, and not in ``*`` or ``**``."""
        args = [] if passing.call is None else passing.call.args
        before = args[: next((place for place, one in enumerate(args) if one is arg), 0)]
        if arg.star or any(one.star for one in before):
            return False
        if arg.keyword is not None:
            named = [param.name.value for kind, param in function.parameters if not kind.startswith("var_")]
            return arg.keyword.value in named
        place = len(before) + self._skipped(function, passing)
        kinds = [kind for kind, _ in function.parameters]
        return place < len(kinds) and kinds[: place + 1].count("var_positional") == 0 and kinds[place] != "keyword_only"

    def _called(self, callee: Thing, passing: Passing, frames: tuple[_Frame, ...], seen: set[object]) -> list[Thing]:
        if callee.kind == "outside" and passing.call is not None:
            self.made.add(passing.call)
        fixture = self.found[callee.name] if self._stops and callee.kind == "fixture" else None
        if fixture is not None and fixture.function is not None:
            given = [one for one in self._passed_on_by(fixture.function) if one.kind != "fixture"]
            return [thing for one in given for thing in self._called(one, passing, frames, seen)] or [UNKNOWN]
        return super()._called(callee, passing, frames, seen)

    def _callees(
        self, func: libcst.BaseExpression, scope: Scope, frames: tuple[_Frame, ...], seen: set[object]
    ) -> Iterator[Thing]:
        """Yield what a call may call: what a fixture of the project gives, where that stands for itself."""
        for thing in super()._callees(func, scope, frames, seen):
            fixture = self.found[thing.name] if thing.kind == "fixture" else None
            yield from [thing] if fixture is None or fixture.function is None else self._passed_on_by(fixture.function)

    def _entered(
        self,
        context: libcst.BaseExpression | None,
        method: str,
        scope: Scope,
        frames: tuple[_Frame, ...],
        seen: set[object],
    ) -> list[Thing]:
        """Return what ``with`` gives: by the values of a fixture where the name of one is entered."""
        requested = self._requested(context, scope) if isinstance(context, libcst.Name) else None
        if requested is None:
            return super()._entered(context, method, scope, frames, seen)
        if (key := (*requested, method)) in seen:
            return []
        seen.add(key)
        self.is_through, found = True, list[Thing]()
        function, position = requested
        for fixture in self.filling(function, function.parameters[position][1].name.value):
            if fixture is None or fixture.function is None:
                return [UNKNOWN]
            raw = fixture.function
            for value in raw.yielded if raw.is_generator else raw.returned:
                found += self._entered(value, method, raw.scope, (), seen)
        return found

    def _given_by(self, fixture: RawFunction, seen: set[object]) -> Iterator[Thing]:
        for value in fixture.yielded if fixture.is_generator else fixture.returned:
            yield from self._read(value, fixture.scope, (), seen)

    def _value_of(self, fixture: FixtureAt | None, seen: set[object]) -> Iterable[Thing]:
        """Return what a request of a fixture gives."""
        self.is_through = True
        spec = None if fixture is None or fixture.kwik is None else self.symbols.manifest.fixtures[fixture.kwik]
        if self._stops or (spec is not None and spec.use == "await_call"):
            key = (
                "" if fixture is None else f"{fixture.name} {fixture.kwik} {fixture.function and fixture.function.name}"
            )
            self.found[key] = fixture
            given = [] if fixture is None or fixture.function is None else self._passed_on_by(fixture.function)
            return given if given and all(one.kind == "fixture" for one in given) else [Thing("fixture", key)]
        if spec is not None:
            return [Thing("instance", spec.value_type)]
        return [UNKNOWN] if fixture is None or fixture.function is None else self._given_by(fixture.function, seen)

    def _passed_on_by(self, fixture: RawFunction) -> list[Thing]:
        """Return what a fixture gives while ``fixtures_behind`` reads: each is read once, whatever leads to it."""
        if fixture not in self._passing_on:
            self._passing_on[fixture] = []  # one that gives itself on gives nothing
            self._passing_on[fixture] = list(dict.fromkeys(self._given_by(fixture, set())))
        return self._passing_on[fixture]

    def _read(
        self, expression: libcst.BaseExpression, scope: Scope, frames: tuple[_Frame, ...], seen: set[object]
    ) -> list[Thing]:
        if self._stops and isinstance(expression, libcst.Tuple):
            key = f"{scope.name} {id(expression)}"
            self._tuples[key] = expression, scope, frames
            return [Thing("tuple", key)]
        match expression:
            case libcst.Subscript(
                value=value, slice=[libcst.SubscriptElement(slice=libcst.Index(value=libcst.Integer() as index))]
            ) if self._stops and (expression, scope, frames) not in seen:
                return self._part(value, scope, (index.evaluated_value,), frames, {*seen, (expression, scope, frames)})
            case libcst.Attribute(value=marker, attr=libcst.Name(value=method)) if (
                method == DEPENDENCY and self._markers is None  # no marker is what another one was given
            ):
                # Each call of a function has a frame of its own, so a marker that is made of itself is known by them.
                key = expression, tuple(frame.passing.call for frame in frames)
                if key in seen:
                    return []
                seen.add(key)
                if (found := self._given_to_marker(marker, scope, frames, seen)) is not None:
                    return found
        return super()._read(expression, scope, frames, seen)

    def _given_to_marker(
        self, marker: libcst.BaseExpression, scope: Scope, frames: tuple[_Frame, ...], seen: set[object]
    ) -> list[Thing] | None:
        """Return what ``Depends(...)`` was given, None when an expression may be something else than that."""
        outer, self._markers = self._markers, []
        things, given = self._read(marker, scope, frames, {*seen}), self._markers
        self._markers = outer
        if not things or any(one != MARKER for one in things):
            return None
        self.is_through = True
        return [thing for value, at, inside in given for thing in self._read(value, at, inside, seen)]

    def _bound(self, binding: Binding, frames: tuple[_Frame, ...], seen: set[object]) -> Iterable[Thing]:
        if self._stops and isinstance(binding, Derived) and binding.path and not binding.is_rest:
            return self._part(binding.source, binding.scope, binding.path, frames, set(seen))
        return super()._bound(binding, frames, seen)

    def _part(
        self,
        source: libcst.BaseExpression,
        scope: Scope,
        path: tuple[int | None, ...],
        frames: tuple[_Frame, ...],
        seen: set[object],
    ) -> list[Thing]:
        """Return what a path leads to in the tuples that an expression may stand for, or that a fixture gives."""
        index, *rest = path
        if index is None:
            return [UNKNOWN]
        things, found = self._read(source, scope, frames, seen), list[Thing]()
        for thing in things:
            fixture = self.found[thing.name] if thing.kind == "fixture" else None
            if fixture is not None and fixture.function is not None:
                things += [one for one in self._passed_on_by(fixture.function) if one not in things]
                continue
            tuple_, inside, own = self._tuples.get(thing.name, (None, scope, frames))
            elements = [] if tuple_ is None else tuple_.elements[: index + 1]
            if len(elements) <= index or any(isinstance(one, libcst.StarredElement) for one in elements):
                found.append(UNKNOWN)
            elif rest:
                found += self._part(elements[index].value, inside, tuple(rest), own, set(seen))
            else:
                found += self._read(elements[index].value, inside, own, set(seen))
        return found or [UNKNOWN]

    def _requested(self, name: libcst.Name, scope: Scope) -> tuple[RawFunction, int] | None:
        """Return the parameter of a test or fixture that a name is, when pytest fills it."""
        _, bindings = self.symbols.possible_bindings(name.value, scope)
        match bindings:
            case [Received(function=function, position=position)] if not self._code.is_bound(name):
                is_filled = name.value in self.symbols.fixture_parameters(function)
                return (function, position) if is_filled else None
        return None

    def _reference(
        self,
        expression: libcst.Name | libcst.Attribute,
        scope: Scope,
        frames: tuple[_Frame, ...],
        seen: set[object],
    ) -> list[Thing]:
        if isinstance(expression, libcst.Name) and (requested := self._requested(expression, scope)) is not None:
            return self._parameter(*requested, frames, seen)
        self._untyped = expression if self._stops or self._markers is not None else None
        return super()._reference(expression, scope, frames, seen)

    def _type(self, expression: libcst.BaseExpression, scope: Scope) -> str | None:
        # The fixture is wanted there, and not the class of its value.
        return None if expression is self._untyped else super()._type(expression, scope)

    def _parameter(
        self, function: RawFunction, position: int, frames: tuple[_Frame, ...], seen: set[object]
    ) -> list[Thing]:
        name = function.parameters[position][1].name.value
        if name not in self.symbols.fixture_parameters(function):
            return super()._parameter(function, position, frames, seen)
        if (function, position) in seen:
            return []
        # Whoever reads it next gets the same: ``make(client)`` and ``make(own)`` call one function.
        inside = {*seen, (function, position)}
        return [thing for fixture in self.filling(function, name) for thing in self._value_of(fixture, inside)]

    def _result(self, call: libcst.Call, scope: Scope, frames: tuple[_Frame, ...], seen: set[object]) -> list[Thing]:
        if call in self.known:
            return [Thing("made", self.known[call])]
        if self._markers is not None and self.symbols.resolve(call.func, scope) in names.DEPENDENCY_MARKERS:
            given = argument(call, 0, DEPENDENCY)
            self._markers += [] if given is None else [(given, scope, frames)]
            return [UNKNOWN if given is None else MARKER]
        # A function may give back what a fixture gave it, or a marker.
        self._untyped = call if self._stops or self._markers is not None else None
        if isinstance(call.func, libcst.Attribute) and call.func.attr.value == GET_FIXTURE:
            function = self._test_around(scope)
            requested = () if function is None else self._asked_with(call, scope, function)
            return [thing for fixture in requested for thing in self._value_of(fixture, seen)] or [UNKNOWN]
        return super()._result(call, scope, frames, seen)

    def _asked_with(self, call: libcst.Call, scope: Scope, function: RawFunction) -> list[FixtureAt | None]:
        """Return the fixtures that ``getfixturevalue`` gives in a test or fixture, none when no name is in sight."""
        name, symbols = argument(call, 0, "argname"), self.symbols
        if isinstance(name, libcst.Name):
            # That of a function or lambda inside the test is another one, whose values are not looked for.
            inner = name.value in scope.inner_names and name.value not in scope.inner_bindings
            binder, _ = symbols.possible_bindings(name.value, scope)
            if inner or binder is not symbols.possible_bindings(name.value, function.scope)[0]:
                return []
        if not isinstance(name, libcst.SimpleString):
            self.asked.add(call)
        return [one for asked in symbols.names_asked(function, call) or () for one in self.filling(function, asked)]

    def _test_around(self, scope: Scope | None) -> RawFunction | None:
        """Return the test or fixture whose code a scope is part of."""
        while scope is not None:
            info = self.symbols.function_of.get(scope)
            if info is not None and info.pytest_role is not None:
                return self.symbols.raw_functions[scope]
            scope = scope.parent
        return None


class _TablesOfTests(Tables):
    """
    Finds what tables, marks and loops give the tests, for the markers in them.

    Also read are the tables that a fixture gives, and what tests give a function that they have from a fixture. Not
    read are the parameters of a lambda and the ``params`` of a fixture.
    """

    def __init__(
        self, symbols: SymbolIndex, graph: CallGraph, reader: _Reader, calls: Mapping[libcst.Call, str]
    ) -> None:
        self._reader = reader
        self._calling: dict[str, list[tuple[libcst.Call, Scope]]] = {}
        """The calls that only fixtures explain, by the function that they run."""
        for site in graph.code.calls:
            if site.node in calls:
                self._calling.setdefault(calls[site.node], []).append((site.node, site.scope))
        super().__init__(symbols, graph, lambda *_: None)

    def markers(self, node: libcst.BaseExpression, scope: Scope) -> Iterator[Taken]:
        """Yield what may give a ``Depends(...)``: names and calls, also of what is called out of a table."""
        for one in self._read(node, scope):
            yield one
            if isinstance(one.node, libcst.Call):
                # What it is given is of another scope, and seldom says which function the marker has.
                yield from (
                    Taken(libcst.Call(other.node), other.scope) for other in self._read(one.node.func, one.scope)
                )

    def _bound(self, binding: Binding) -> frozenset[Taken]:
        found = super()._bound(binding)
        if not isinstance(binding, Received):
            return found
        function, name = binding.function, binding.function.parameters[binding.position][1].name.value
        calls = [(one.call, one.scope) for one in self._callers.get(function, ()) if one.call is not None]
        calls += self._calling.get(function.name, [])
        given = [
            (arg.value, scope)
            for call, scope in calls
            for arg in call.args
            if self._parameter(function, call, arg.value) == name
        ]
        if name in self._symbols.fixture_parameters(function):
            fixtures = [one.function for one in self._reader.filling(function, name) if one is not None]
            given += [
                (value, one.scope) for one in fixtures if one is not None for value in (*one.yielded, *one.returned)
            ]
        return found.union(*(self._read(*one) for one in given))


# -- what the tests do with it ---------------------------------------------------------------------------------


class _Builder:
    """Finds the fixtures of a project, and the calls that only they explain."""

    def __init__(self, symbols: SymbolIndex, config: Config, manifest: Manifest) -> None:
        self._symbols, self._config, self._manifest = symbols, config, manifest
        self._graph = CallGraph.build(symbols)
        self._reader = _Reader(symbols, self._graph)
        self._tests = symbols.test_modules
        self._modules = self._tests | {info.module for info in symbols.functions.values() if info.pytest_role}
        """The modules whose code may have the value of a fixture."""
        own = [
            symbols.raw_functions[scope] for scope, info in symbols.function_of.items() if info.pytest_role == "fixture"
        ]
        self._given = {
            (raw.name, thing.name): None
            for raw in own
            for thing in self._reader.given_by(raw)
            if thing.kind == "function"
        }
        self._add_given_by_functions()
        self._given_by: dict[str, list[str]] = {}
        for holder, function in self._given:
            self._given_by.setdefault(holder, []).append(function)
        self._passing: dict[libcst.Call, list[tuple[RawFunction, Passing]]] = {}
        for function, passings in self._graph.callers.items():
            for passing in passings:
                if passing.call is not None:
                    self._passing.setdefault(passing.call, []).append((function, passing))
        self._has_kwik = self._loads_kwik()
        self._replacing = [*filter(self._replaces, symbols.project_fixtures())] if self._has_kwik else []
        self._calls: dict[libcst.Call, str] = {}
        self._unproven: dict[libcst.Call, tuple[str, ...]] = {}
        self._alike: dict[str, set[str]] = {}
        self._coroutines: set[str] = set()
        self._named: set[libcst.Call] = set()
        self._followed: set[libcst.Call] = set()
        """The calls of ``getfixturevalue`` with a name in sight that give a function which code in sight calls."""
        self._of_markers: list[tuple[libcst.Call, list[tuple[libcst.BaseExpression, Scope]]]] = []
        """The calls of ``marker.dependency`` of which nothing says so far what the marker is, each with the marker."""

    def build(self) -> FixtureGraph:
        """Return the graph."""
        retyped = [one for one in self._replacing if self._manifest.fixtures[one.name].fate == "retyped"]
        functions = [
            (one.function, self._manifest.fixtures[one.name].use)
            for one in retyped
            if one.function is not None and not self._config.matches_keep_sync(one.function.name)
        ]
        callables = {raw.name for raw, use in functions if use == "await_call"}
        self._coroutines.update(
            function for holder, function in self._given if holder in callables and self._may_be_coroutine(function)
        )
        unresolved: dict[str, list[Site[libcst.Call]]] = {module: [] for module in sorted(self._modules)}
        for site in self._graph.code.calls:
            if site.module in self._modules and not site.is_quoted and not self._is_resolved(site):
                unresolved[site.module].append(site)
                self._read_call(site)
        self._read_markers()
        passed_on = tuple(self._passed_on())
        replacing = self._replacing if self._has_kwik else None
        clients = Clients(self._symbols, self._reader, self._graph.code, replacing, unresolved)
        return FixtureGraph(
            calls=self._calls | clients.requests,
            clients=clients,
            unproven=self._unproven,
            alike={name: tuple(sorted(others)) for name, others in sorted(self._alike.items())},
            given=frozenset(self._given),
            passed_on=passed_on,
            called_there=self._called_there(passed_on),
            unnamed=self._unnamed(),
            for_client=clients.for_client,
            replacing=frozenset(raw.name for raw, use in functions if use != "await_call"),
            overriding=frozenset(one.function.name for one in self._replacing if one.function is not None),
            coroutines=frozenset(one for one in self._coroutines if not self._symbols.functions[one].is_async),
            corrected=frozenset(one for one in self._coroutines if self._symbols.functions[one].is_async),
            named=frozenset(self._named),
            tables=frozenset(self._tables()),
            fixtures=self._nodes(),
            replacing_kwik=tuple({(one.name, one.function or one.place): one for one in self._replacing}.values()),
            _reader=self._reader,
        )

    # -- the fixtures ------------------------------------------------------------------------------------------

    def _loads_kwik(self) -> bool:
        """Tell whether the tests have the fixtures of kwik: a plugin names them, or a test asks for one."""
        symbols = self._symbols
        plugins = symbols.registered_plugins()
        if plugins is None or any(plugin.partition(".")[0] == "kwik" for plugin in plugins):
            return True
        return any(one.kwik is not None for one in symbols.project_fixtures()) or any(
            parameter.fixture is not None and not symbols.fixtures_filling(raw, parameter.name)
            for raw, info in ((symbols.raw_functions[info.scope], info) for info in symbols.functions.values())
            for parameter in info.parameters
        )

    def _replaces(self, fixture: FixtureAt) -> bool:
        return fixture.kwik is None and fixture.name in self._manifest.fixtures

    def _nodes(self) -> dict[str, tuple[Fixture, ...]]:
        found: dict[str, dict[Fixture, None]] = {
            name: {self._of_kwik(name, name): None} for name in self._manifest.fixtures
        }
        for fixture in self._symbols.project_fixtures():
            if fixture.kwik is not None:
                node = self._of_kwik(fixture.name, fixture.kwik)
            elif fixture.function is not None:
                node = self._of_project(fixture.name, fixture.function)
            else:
                continue
            found.setdefault(fixture.name, {})[node] = None
        return {name: tuple(nodes) for name, nodes in found.items()}

    def _of_kwik(self, name: str, kwik: str) -> Fixture:
        spec = self._manifest.fixtures[kwik]
        return Fixture(name, None, kwik=kwik, is_async=spec.is_async, use=spec.use, value_type=spec.value_type)

    def _of_project(self, name: str, raw: RawFunction) -> Fixture:
        symbols = self._symbols
        given = [symbols.functions[function] for holder, function in self._given if holder == raw.name]
        value_types = {symbols.given_type(symbols.raw_functions[info.scope]) for info in given} or {
            symbols.given_type(raw)
        }
        return Fixture(
            name,
            raw.name,
            is_async=symbols.functions[raw.name].is_async,
            use="await_call" if given and all(info.is_async for info in given) else "value",
            value_type=value_types.pop() if len(value_types) == 1 else None,
        )

    # -- the calls of what they give ---------------------------------------------------------------------------

    def _is_resolved(self, site: Site[libcst.Call]) -> bool:
        found = resolve_call(
            site.node, module=site.module, function=site.owner, symbols=self._symbols, manifest=self._manifest
        )
        return isinstance(found, Resolved)

    def _read_call(self, site: Site[libcst.Call]) -> None:
        """Note what a call leads to, when a fixture gives its callee."""
        things = self._reader.things(site.node.func, site.scope)
        functions = list(dict.fromkeys(filter(None, map(self._function, things))))
        of_kwik = list(dict.fromkeys(filter(None, map(self._coroutine_of_kwik, things))))
        if not self._reader.is_through or not (functions or of_kwik):
            markers = [*self._markers_behind(site.node.func, site.scope)]
            self._of_markers += [(site.node, markers)] if markers else []
            return
        self._followed |= self._reader.asked
        is_known = all(self._function(thing) or self._coroutine_of_kwik(thing) for thing in things)
        is_known = is_known and all(map(self._is_transparent, functions))
        if is_known and of_kwik and all(map(self._may_be_coroutine, functions)):
            # The call is awaited for those of kwik, so the others have to be coroutines too.
            self._calls[site.node] = of_kwik[0]
            self._coroutines.update(functions)
        elif is_known and functions and not of_kwik and (len(functions) == 1 or self._are_of_tests(functions)):
            first, *others = functions
            self._calls[site.node] = first
            if others:
                self._alike.setdefault(first, set()).update(others)
        else:
            self._unproven[site.node] = (*functions, *of_kwik)

    def _read_markers(self) -> None:
        """
        Note what a call of ``marker.dependency`` may run, when a table, a mark or a loop gives the ``Depends(...)``.

        As for a function out of a table, nothing proves that the call gives a coroutine.
        """
        tables = _TablesOfTests(self._symbols, self._graph, self._reader, self._calls) if self._of_markers else None
        for call, markers in self._of_markers if tables is not None else ():
            functions = dict[str, None]()
            for one in (one for marker, scope in markers for one in tables.markers(marker, scope)):
                things = self._reader.things(libcst.Attribute(one.node, libcst.Name(DEPENDENCY)), one.scope)
                functions |= dict.fromkeys(filter(None, map(self._function, things)))
            if functions:
                self._unproven[call] = tuple(sorted(functions))

    def _markers_behind(
        self, func: libcst.BaseExpression, scope: Scope
    ) -> Iterator[tuple[libcst.BaseExpression, Scope]]:
        """Yield the markers whose ``.dependency`` a call runs, read there or for a variable."""
        match func:
            case libcst.Attribute(value=marker, attr=libcst.Name(value=method)) if method == DEPENDENCY:
                yield marker, scope
            case libcst.Name(value=name):
                for one in self._symbols.possible_bindings(name, scope)[1]:
                    if isinstance(one, Assigned) and isinstance(one.value, libcst.Attribute):
                        yield from self._markers_behind(one.value, one.scope)

    def _function(self, thing: Thing) -> str | None:
        """Return the function of the project that a call of a thing runs."""
        name: str | None = thing.name if thing.kind == "function" else None
        if thing.kind == "instance" and thing.name in self._symbols.classes:
            name = self._symbols.find_method(thing.name, "__call__")
        return name if name in self._symbols.functions else None

    def _coroutine_of_kwik(self, thing: Thing) -> str | None:
        """Return the coroutine of kwik that a call of a thing gives."""
        if thing.kind == "fixture":
            fixture = self._reader.found[thing.name]
            return None if fixture is None else fixture.kwik
        is_coroutine = thing.kind == "outside" and self._manifest.is_coroutine(thing.name)
        return self._symbols.canonical(thing.name) if is_coroutine else None

    def _is_transparent(self, function: str) -> bool:
        """Tell whether a call of a function runs it, and gives its result."""
        return all(
            is_transparent(decorator, self._symbols) for decorator in self._symbols.functions[function].decorators
        )

    def _are_of_tests(self, functions: Iterable[str]) -> bool:
        return all(self._symbols.functions[function].module in self._tests for function in functions)

    def _may_be_coroutine(self, function: str) -> bool:
        """Tell whether a function is one of the tests that a call can await, or could once it is ``async def``."""
        return self._are_of_tests([function]) and not self._symbols.functions[function].is_generator

    # -- what is done with it otherwise ------------------------------------------------------------------------

    def _passed_on(self) -> Iterator[ValueReference]:
        """Yield the places that give what fixtures give to something that is not followed, or keep it there."""
        code = self._graph.code
        for site, use, call in code.named:
            if use != "value" and not self._is_followed(site, call):
                yield from self._leaving(site, use, call)
        for target, site in code.stored:
            if not self._is_of_class(target, site.scope):
                yield from self._leaving(site, "value", None)

    def _leaving(
        self, site: Site[libcst.BaseExpression], use: Use, call: libcst.Call | None
    ) -> Iterator[ValueReference]:
        """Yield the functions that an expression stands for because of a fixture, with those that they give in turn."""
        things = self._reader.things(site.node, site.scope) if site.module in self._modules else []
        if not self._reader.is_through:
            return
        found = dict.fromkeys(self._function(one) or self._coroutine_of_kwik(one) for one in things)
        for function in dict.fromkeys(name for one in found if one is not None for name in self._with_given(one)):
            span = self._symbols.span_of(site.module, site.node)
            yield ValueReference(function, site.caller, site.module, span, use, site.node, call, call)

    def _is_followed(self, site: Site[libcst.BaseExpression], call: libcst.Call | None) -> bool:
        """Tell whether what a call is given is followed into it, or only looked at there."""
        if call is None:
            return False
        arg = next(arg for arg in call.args if site.node in _named_by(arg.value))
        if (functions := self._passing.get(call)) is not None:
            return all(
                function.scope.module in self._modules and self._reader.takes(function, passing, arg)
                for function, passing in functions
            )  # what the application does with it is not read
        name = self._symbols.resolve(call.func, site.scope) or ""
        if name in names.DEPENDENCY_MARKERS:
            return True  # FastAPI awaits a coroutine function, and ``_given_to_marker`` finds it for a test
        if name == names.PARTIAL:
            return arg is call.args[0]
        return name.startswith("builtins.") and name not in names.SYNC_CONSUMERS | KEEPING

    def _is_of_class(self, target: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether an assignment is to an attribute of ``self``, which the methods of the class read."""
        match target:
            case libcst.Attribute(value=libcst.Name(value=name)):
                _, bindings = self._symbols.possible_bindings(name, scope)
                return any(isinstance(one, Received) and one.function.scope.self_name == name for one in bindings)
        return False

    def _with_given(self, function: str) -> Iterator[str]:
        """Yield a function, and those that it gives, also through others."""
        found = [function]
        for current in found:
            yield current
            found += [given for given in self._given_by.get(current, ()) if given not in found]

    def _add_given_by_functions(self) -> None:
        """Add what the functions that fixtures give return, when that is a function too: a maker of makers."""
        pending = [function for _, function in self._given]
        while pending:
            function = pending.pop()
            for thing in self._reader.returned(function) if self._are_of_tests([function]) else ():
                if thing.kind == "function" and (function, thing.name) not in self._given:
                    self._given[function, thing.name] = None
                    pending.append(thing.name)

    def _called_there(self, passed_on: Iterable[ValueReference]) -> dict[libcst.CSTNode, tuple[libcst.Call, ...]]:
        """
        Return, for what a mock or a namespace gets as an attribute, the calls of that attribute in the project.

        It may take the place of another object, as in ``monkeypatch.setattr(crud, "crud_books", Mock(create=make))``:
        what calls the one of that name then calls it, by the name that it has in its own module too.
        """
        wanted = self._attributes_of_mocks(passed_on)
        found: dict[libcst.CSTNode, tuple[libcst.Call, ...]] = {}
        replaced: dict[str, set[libcst.Call]] = {}
        for site in self._graph.code.calls if wanted else ():
            for name, new in self._put_in_place(site):
                replaced.setdefault(name, set()).update(new)
        for site in self._graph.code.calls if wanted else ():
            func = site.node.func
            if isinstance(func, libcst.Attribute) and func.attr.value in wanted:
                made = self._reader.made_behind(func.value, site.scope)
                if (name := self._symbols.resolve(func.value, site.scope)) is not None:
                    there = f"{site.module}.{get_full_name_for_node(func.value)}"
                    made |= replaced.get(name, set()) | replaced.get(there, set())
                for call, node in wanted[func.attr.value]:
                    if call in made:
                        found[node] = (*found.get(node, ()), site.node)
        return found

    def _attributes_of_mocks(
        self, passed_on: Iterable[ValueReference]
    ) -> dict[str, list[tuple[libcst.Call, libcst.CSTNode]]]:
        """Return what mocks and namespaces get as attributes, by name, each with the call that makes the object."""
        found: dict[str, list[tuple[libcst.Call, libcst.CSTNode]]] = {}
        for reference in passed_on:
            call = reference.call
            scope = self._symbols.scope_named(reference.holder, reference.module, reference.span)
            if call is not None and self._symbols.resolve(call.func, scope) in names.WITH_ATTRIBUTES:
                arg = next(arg for arg in call.args if reference.node in _named_by(arg.value))
                if arg.keyword is not None:
                    found.setdefault(arg.keyword.value, []).append((call, reference.node))
        return found

    def _put_in_place(self, site: Site[libcst.Call]) -> Iterator[tuple[str, set[libcst.Call]]]:
        """Yield what a call of ``setattr``, ``patch`` or ``patch.object`` replaces, with what makes the new one."""
        path = (get_full_name_for_node(site.node.func) or "").split(".")
        if site.module not in self._tests or not (path[-1] in {"setattr", "patch"} or path[-2:] == ["patch", "object"]):
            return
        match [arg.value for arg in site.node.args if arg.keyword is None or arg.keyword.value == "new"]:
            case [libcst.SimpleString() as path, new]:
                yield str(path.evaluated_value), self._reader.made_behind(new, site.scope)
            case [target, libcst.SimpleString() as name, new]:
                holder = self._symbols.resolve(target, site.scope)
                yield f"{holder}.{name.evaluated_value}", self._reader.made_behind(new, site.scope)

    def _unnamed(self) -> dict[libcst.Call, tuple[str, ...]]:
        """
        Return the calls of ``getfixturevalue`` whose name is not literal, with the functions that these may give.

        One that gives a function which code in sight calls is left out: that call is read as any other.
        """
        symbols, found = self._symbols, {}
        for scope, raw in symbols.raw_functions.items():
            for call in raw.asked if scope.module in self._modules else ():
                # The outer function comes first: it is the one that a mark gives the name to.
                is_followed = call in self._followed or isinstance(argument(call, 0, "argname"), libcst.SimpleString)
                if call in found or is_followed:
                    continue
                named = symbols.names_asked(raw, call)
                if named is None:
                    given = [function for _, function in self._given]
                    if self._has_kwik:
                        given += [name for name, spec in self._manifest.fixtures.items() if spec.use == "await_call"]
                else:
                    self._named.add(call)
                    fixtures = [one for name in named for one in self._reader.filling(raw, name) if one is not None]
                    given = [name for one in fixtures for name in self._given_through(one)]
                found[call] = tuple(dict.fromkeys(given))
        return found

    def _given_through(self, fixture: FixtureAt) -> Iterator[str]:
        """Yield the functions that a fixture gives: one of kwik that gives an async callable stands for that."""
        if fixture.kwik is not None and self._manifest.fixtures[fixture.kwik].use == "await_call":
            yield fixture.kwik
        if fixture.function is not None:
            yield from self._given_by.get(fixture.function.name, ())

    # -- tables ------------------------------------------------------------------------------------------------

    def _tables(self) -> Iterator[libcst.Call]:
        """Yield the calls in tests, each a statement, that make or drop tables on an engine or connection."""
        for site in self._graph.code.calls:
            func, owner = site.node.func, site.owner
            is_one = isinstance(func, libcst.Attribute) and func.attr.value in names.SYNC_OBJECT_METHODS
            if not is_one or site.module not in self._tests or owner is None:
                continue
            bind = argument(site.node, 0, names.BIND)
            kind = None if bind is None else self._symbols.origins.value(bind, site.scope).kind
            statement = m.SimpleStatementLine(
                body=[m.Expr(value=m.MatchIfTrue(lambda node, own=site.node: node is own))]
            )
            if kind in {names.ENGINE, names.CONNECTION} and m.findall(owner.node, statement):
                yield site.node


# -- the rewrite -----------------------------------------------------------------------------------------------


AWAITABLE = "collections.abc.Awaitable"
"""What a call of a coroutine function gives, as a type."""


class FixtureRewrites(Hook):
    """The tables that fixtures and tests create or drop on an async engine, and the types of functions they give."""

    def __init__(self, context: ModuleContext) -> None:
        """Start without any type to edit."""
        super().__init__(context)
        self._types: set[libcst.CSTNode] = set()
        """Each ``Callable[..., Book]`` of a function that a fixture gives, and that is a coroutine function now."""

    def visit_FunctionDef(self, node: libcst.FunctionDef) -> None:
        """Note the types of what a fixture gives, and of what a fixture or test asks for."""
        symbols, analysis = self.context.symbols, self.context.analysis
        info = symbols.owners[node]
        raw = symbols.raw_functions[info.scope]
        annotated = [(node.returns, raw.yielded or raw.returned)]
        annotated += [(param.annotation, (param.name,)) for _, param in raw.parameters]
        for annotation, values in annotated if getattr(info, "pytest_role", None) else ():
            things = [thing for value in values for thing in analysis.facts.fixtures.things(value, info.scope)]
            if (
                annotation
                and things
                and all(one.kind == "function" and one.name in analysis.to_async for one in things)
            ):
                found = m.findall(annotation, m.Subscript(slice=[m.AtLeastN(n=2)]))
                types = [one for one in found if symbols.resolve(one.value, raw.outer) in names.CALLABLES]
                # A function that it takes as a parameter is another one.
                self._types |= {*types} - {inner for one in types for inner in m.findall(one.slice[0], m.Subscript())}

    def leave_Subscript(self, original: libcst.Subscript, updated: libcst.Subscript) -> libcst.Subscript:
        """Write ``Callable[..., Awaitable[Book]]``: a call of the function has to be awaited."""
        if original not in self._types:
            return updated
        form = libcst.parse_expression(self.context.imports.name_for(AWAITABLE, self.context.scope))
        result = libcst.Subscript(form, [updated.slice[-1].with_changes(comma=libcst.MaybeSentinel.DEFAULT)])
        last = updated.slice[-1].with_changes(slice=libcst.Index(result))
        return updated.with_changes(slice=[*updated.slice[:-1], last])

    def leave_SimpleStatementLine(
        self, original: libcst.SimpleStatementLine, updated: libcst.SimpleStatementLine
    ) -> libcst.BaseStatement:
        """Run ``metadata.create_all(engine)`` through ``run_sync`` of a connection: a later hook gets a ``With``."""
        match original.body, updated.body:
            case [libcst.Expr(value=libcst.Call() as call)], [libcst.Expr(value=libcst.Call() as changed)]:
                if self.context.at(call) in self.context.analysis.table_sites:
                    return self._through_run_sync(call, changed, updated)
        return updated

    def _through_run_sync(
        self, original: libcst.Call, updated: libcst.Call, line: libcst.SimpleStatementLine
    ) -> libcst.BaseStatement:
        bind = argument(original, 0, names.BIND)
        place = next(place for place, arg in enumerate(original.args) if arg.value is bind)
        given = updated.args[place].value
        others = [arg for other, arg in enumerate(updated.args) if other != place]
        kind = self.context.symbols.origins.value(cast("libcst.BaseExpression", bind), self.context.scope).kind
        name = self._free_name()
        connection = given if kind == names.CONNECTION else libcst.Name(name)
        args = [libcst.Arg(updated.func), *_on_one_line(others)]
        call = libcst.Call(_attribute(connection, names.RUN_SYNC), args)
        awaited = libcst.Expr(self.context.awaited(original, call))
        kept = {comment.value for comment in _comments_in(call)}
        lost = [libcst.EmptyLine(comment=one) for one in _comments_in(original) if one.value not in kept]
        line = line.with_changes(leading_lines=[*line.leading_lines, *lost])
        if kind == names.CONNECTION:
            return line.with_changes(body=[awaited])
        item = libcst.WithItem(libcst.Call(_attribute(given, "begin")), libcst.AsName(libcst.Name(name)))
        body = libcst.IndentedBlock([libcst.SimpleStatementLine([awaited])], header=line.trailing_whitespace)
        return libcst.With([item], body, libcst.Asynchronous(), leading_lines=line.leading_lines)

    def _free_name(self) -> str:
        """Return a name for the connection that the function around the statement does not use."""
        function = next(node for node in self.context.parents if isinstance(node, libcst.FunctionDef))
        used = {node.value for node in m.findall(function, m.Name()) if isinstance(node, libcst.Name)}
        return next(name for name in _connection_names() if name not in used)


def _has_session(value: Value) -> bool:
    """Tell whether a value is an async session or engine, or an object or container that was made with one."""
    parts = [*(one for _, one in value.given or ()), *([] if value.item is None else [value.item])]
    return value.state == State.ASYNC or any(map(_has_session, parts))


def _unpacks_into_attribute(node: libcst.FunctionDef) -> bool:
    """Tell whether a function assigns to several places at once, of which one is an attribute or an item."""
    targets = (target for target in m.findall(node.body, m.AssignTarget(target=m.Tuple() | m.List())))
    return any(m.findall(target, m.Element(value=m.Attribute() | m.Subscript())) for target in targets)


def _requested_by(fixture: str) -> set[str]:
    """Return the fixtures that one of kwik requests, directly or through others of kwik."""
    found = {fixture}
    pending = [fixture]
    while pending:
        following = set(names.KWIK_REQUESTS.get(pending.pop(), ())) - found
        found |= following
        pending += following
    return found - {fixture}


def _named_by(node: libcst.BaseExpression) -> Iterator[libcst.BaseExpression]:
    """Yield the names and dotted names that an expression may give as its value."""
    match node:
        case libcst.IfExp(body=left, orelse=right) | libcst.BooleanOperation(left=left, right=right):
            yield from (*_named_by(left), *_named_by(right))
        case libcst.NamedExpr(value=value):
            yield from _named_by(value)
        case _:
            yield node


def _connection_names() -> Iterator[str]:
    yield from ("conn", "connection")
    yield from (f"conn_{number}" for number in count(2))


def _attribute(value: libcst.BaseExpression, name: str) -> libcst.Attribute:
    """Return an attribute of an expression, which gets the parentheses it needs."""
    if not isinstance(value, PRIMARIES) and not value.lpar:
        value = value.with_changes(lpar=[libcst.LeftParen()], rpar=[libcst.RightParen()])
    return libcst.Attribute(value, libcst.Name(name))


def _comments_in(node: libcst.CSTNode) -> list[libcst.Comment]:
    return [found for found in m.findall(node, m.Comment()) if isinstance(found, libcst.Comment)]


def _on_one_line(args: Iterable[libcst.Arg]) -> list[libcst.Arg]:
    plain = libcst.SimpleWhitespace("")
    return [arg.with_changes(comma=libcst.MaybeSentinel.DEFAULT, whitespace_after_arg=plain) for arg in args]


# -- the report ------------------------------------------------------------------------------------------------

TAKES_PLACE = "`{}` takes the place of kwik's fixture `{}`"
GIVES = {
    "value": "which gives a `{}` in 2.0",
    "await_call": "which gives an async callable in 2.0: the call is awaited, for a `{}`",
    "async_with": "which gives an async context manager in 2.0, for a `{}`",
}
OTHER_FATES = {"new": "which is new in 2.0", "removed": "which 2.0 does not have"}
CHECK_CONVERTED = "look at what the conversion has made of it"
USED_BY_KWIK = "the other fixtures of kwik use what it gives"
GIVE_ASYNC = "make it give that"
MAKE_SESSION = "make the session with `rolled_back_session(engine)`: kwik's `client` refuses one made in another way"
AGAIN = "convert again: what uses it here stays as it is until then"
MADE_OTHERWISE = frozenset({"kwik.database.create_async_session", "kwik.database.async_session_scope"})
"""What makes a session that does not record its connection, as ``rolled_back_session`` does for kwik's ``client``."""
CHECK_OTHER = "check that it still does what is needed next to the fixtures of 2.0, or remove it"
WITHOUT_TABLES = "`{}` gets kwik's `engine` alone, which no longer creates the tables"
REQUEST_SCHEMA = "request `kwik_schema` too"
OF_WHOLE = ("CV081", "CV027", "CV082", "CV083")
"""The codes of the entries that are about a function of the tests as a whole, those that ask for an edit first."""


OF_KWIK = ("kwik.models.", "kwik.crud.")
"""The modules of kwik whose names show that a function works with tables."""
IS_SQL = m.Name("text") | m.Attribute(attr=m.Name("text") | m.Name("exec_driver_sql"))
"""What takes SQL as a text."""
WITH_TABLE = re.compile(r"\b(?:from|into|update|join|truncate)\s+[\w\"{]", re.IGNORECASE)
"""Where SQL names a table, also in the code of a text that is put together."""
SHOW_TABLES = names.TEST_CLIENTS | {"sqlalchemy.inspect"}
"""What else shows it: a client sends requests, which are not followed."""


def report(analysis: Analysis, config: Config) -> list[Entry]:  # noqa: ARG001
    """
    Return an entry for each fixture of the project that takes the place of one of kwik, and for what lacks its tables.

    The first is an edit when the value of kwik's has another type in 2.0, unless it gives that already, or a sync
    session on purpose. So it is when the fixture gives its session to code that stays sync, whatever it takes the place
    of. A client that is built by hand is left to the finding for that, and a function at which the analysis has an
    entry, as a fixture outside the path of the tests, to that one.
    """
    overrides, places = _Overrides(analysis), {(entry.path, entry.line) for entry in analysis.entries}
    found = [*filter(None, map(overrides.entry_for, overrides.graph.replacing_kwik))]
    found += _without_tables(analysis, overrides.graph)
    return [entry for entry in found if (entry.path, entry.line) not in places]


def joined(entries: Iterable[Entry]) -> list[Entry]:
    """Return entries with one for each test or fixture that several reports speak of as a whole: it says all."""
    found: dict[tuple[Path, int], list[Entry]] = {}
    others = []
    for one in entries:
        if one.code in OF_WHOLE:
            found.setdefault((one.path, one.line), []).append(one)
        else:
            others.append(one)
    for items in found.values():
        first, *rest = sorted(items, key=lambda one: OF_WHOLE.index(one.code))
        message = "; it ".join([first.message, *(one.message.partition("` ")[2] for one in rest)])
        others.append(replace(first, message=message, fix="; ".join(one.fix or "" for one in [first, *rest])))
    return others


def _without_tables(analysis: Analysis, graph: FixtureGraph) -> Iterator[Entry]:
    """
    Yield an entry for each test or fixture that gets the engine of kwik, and nothing that has the tables created.

    ``kwik_schema`` does that in 2.0, and so does ``create_all``, wherever the code of the function or of a fixture that
    it requests leads to it. What takes the place of one of these two fixtures of kwik has no entry, nor has a fixture
    of kwik itself; for one in the place of another, ``joined`` puts this into the entry that it has.

    There is one only where something shows that tables are used (``_Tables``). It is needless where they are created in
    another way, as by a migration, and for a fixture whose tests all request ``kwik_schema`` themselves.
    """
    facts, symbols, tables = analysis.facts, analysis.facts.symbols, _Tables(analysis, graph)
    apart = {one.function.name for one in graph.replacing_kwik if one.function and one.name in {ENGINE, SCHEMA}}
    sites = [(site.caller, site.node.func) for site in facts.graph.code.calls]
    sites += [(site.caller, site.node) for site in facts.graph.code.reads]
    makers = {name for name, node in sites if m.matches(node, m.Attribute(attr=m.Name(CREATE_ALL)))}
    leading = nearest(dict.fromkeys(makers, ""), callers_in(facts.called))
    creating = {name.partition(f".{LOCALS}.")[0] for name in leading}
    for name, info in symbols.functions.items():
        is_of_kwik = name in apart or name in symbols.manifest.symbols
        if is_of_kwik or not symbols.is_run_by_pytest(symbols.raw_functions[info.scope]):
            continue
        if graph.is_without_tables(name, creating) and tables.are_used_by(name):
            path = symbols.index.modules[info.module].path
            yield entry("CV083", path, info.span.line, WITHOUT_TABLES.format(name), REQUEST_SCHEMA)


class _Tables:
    """
    Tells which tests and fixtures use tables, with what they call.

    That shows a mapped class, something of kwik's models or CRUD, a call of ``sqlalchemy.inspect``, or SQL with a table
    in ``text(...)`` or ``exec_driver_sql(...)``, where one that is not written out there may have one. A client that is
    made by hand counts as well, since its requests are not followed. Not seen: a ``Table`` without a class.
    """

    def __init__(self, analysis: Analysis, graph: FixtureGraph) -> None:
        self._symbols, self._called = analysis.facts.symbols, analysis.facts.called
        self._models, self._graph = Models(self._symbols), graph
        self._answers: dict[str, bool] = {}
        """For each test and fixture, whether its own code leads to a table."""

    @cached_property
    def _getting(self) -> dict[str, set[str]]:
        """For each fixture, the tests and fixtures that get it, also through others."""
        found: dict[str, set[str]] = {}
        for name, info in self._symbols.functions.items():
            if self._symbols.is_run_by_pytest(self._symbols.raw_functions[info.scope]):
                for fixture in self._graph.gets(name):
                    found.setdefault(fixture, set()).add(name)
        return found

    @cached_property
    def _defined_in(self) -> dict[str, list[str]]:
        """The functions in each function of a module or class, with itself."""
        found: dict[str, list[str]] = {}
        for name in self._symbols.functions:
            found.setdefault(name.partition(f".{LOCALS}.")[0], []).append(name)
        return found

    def are_used_by(self, function: str) -> bool:
        """Tell whether a test uses tables, or a fixture or something that gets it does."""
        return self._leads_to_one(function) or any(map(self._leads_to_one, self._getting.get(function, ())))

    def _leads_to_one(self, function: str) -> bool:
        if function not in self._answers:
            inside = dict.fromkeys(self._defined_in[function], "")
            self._answers[function] = any(map(self._names_one, nearest(inside, self._called)))
        return self._answers[function]

    def _names_one(self, function: str) -> bool:
        info = self._symbols.functions.get(function)
        if info is None:
            return function.startswith(OF_KWIK)
        pending: list[libcst.CSTNode] = [self._symbols.raw_functions[info.scope].node.body]
        for node in pending:  # it grows; a function in this one counts when something calls it
            if isinstance(node, libcst.Name | libcst.Attribute):
                name = self._symbols.resolve(node, info.scope) or ""
                is_model = name in self._symbols.classes and self._models.is_mapped(name)
                if is_model or name in SHOW_TABLES or name.startswith(OF_KWIK):
                    return True
            elif isinstance(node, libcst.Call) and node.args and m.matches(node.func, IS_SQL):
                sql = node.args[0].value
                is_written = isinstance(sql, libcst.BaseString)
                if not is_written or WITH_TABLE.search(libcst.Module([]).code_for_node(sql)):
                    return True
            if not isinstance(node, libcst.FunctionDef):
                pending += node.children
        return False


class _Overrides:
    """Says what is left to do for a fixture in the place of one of kwik."""

    def __init__(self, analysis: Analysis) -> None:
        self.graph = graph_of(analysis)
        self._analysis = analysis
        self._symbols = analysis.facts.symbols
        self._awaiting = analysis.to_async | analysis.facts.asynchronous
        """The functions that await something, or would if it were known what they get."""
        self._awaiting |= {item.holder for item in analysis.blocked if item.code != "CV054"}
        self._giving = {item.holder: item for item in analysis.blocked if item.code == "CV081"}
        """The fixtures that give their session to code that stays sync, with what is said of that."""

    def entry_for(self, fixture: FixtureAt) -> Entry | None:
        """Return the entry for one of them, None when there is nothing to do."""
        spec, function = self._symbols.manifest.fixtures[fixture.name], fixture.function
        if fixture.node is None:
            return None  # a library gives it, if it is one at all
        name = f"{fixture.place.name}.{fixture.attribute}" if function is None else function.name
        says = TAKES_PLACE.format(name, fixture.name)
        code, fix = "CV082", CHECK_OTHER
        given = None if function is None else self._giving.get(function.name)
        if spec.fate in OTHER_FATES:
            says = f"{says}, {OTHER_FATES[spec.fate]}"
        elif spec.fate == "retyped":
            is_right = function is not None and (self._builds_client(fixture) or self._is_settled(function, spec))
            is_right = is_right and not (fixture.name == SESSION and self._is_refused(function))
            is_converted = function is not None and self._gives_async(function, spec)
            if given is None and (is_right or not (is_converted or self._is_used_by_async(fixture))):
                return None
            code, fix = "CV081", "" if is_right else self._fix_for(fixture, function if is_converted else None)
            says = f"{says}, {GIVES[spec.use].format(spec.value_type)}"
        if given is not None:
            code, fix = "CV081", f"for `{given.target}`, {given.fix}" + (f"; {fix}" if fix else "")
            says = f"{says}; it uses `{given.target}`: {given.reason}"
        module = fixture.place.module if function is None else function.scope.module
        line = self._symbols.span_of(module, fixture.node).line
        return entry(code, self._symbols.index.modules[module].path, line, says, fix)

    def _fix_for(self, fixture: FixtureAt, converted: RawFunction | None) -> str:
        """Return what to do with a fixture in the place of a retyped one, whose function is there when it is right."""
        origins = self._symbols.origins
        made = () if converted is None else origins.conditions_of(origins.result(converted))
        is_session = fixture.name == SESSION
        if converted is None:
            return f"{MAKE_SESSION if is_session else GIVE_ASYNC}, and {AGAIN}"
        fix = CHECK_CONVERTED
        if any(fixture.name in requested for requested in names.KWIK_REQUESTS.values()):
            fix = f"{fix}: {USED_BY_KWIK}"
        is_right = all(condition.factory not in names.ASYNC_FACTORIES for condition in made)
        is_right = is_right and not (converted is not None and self._is_refused(converted))
        return fix if is_right or not is_session else f"{fix}, and {MAKE_SESSION}"

    def _functions_given(self, fixture: RawFunction) -> list[str]:
        return [function for holder, function in self.graph.given if holder == fixture.name]

    def _passes_on(self, fixture: RawFunction) -> bool:
        """Tell whether a fixture gives the value of one of kwik that it requests."""
        values = fixture.yielded if fixture.is_generator else fixture.returned
        found = [one for value in values for one in self.graph.behind(value, fixture.scope) or (None,)]
        return bool(found) and all(one is not None and one.kwik is not None for one in found)

    def _gives_async(self, fixture: RawFunction, spec: FixtureSpec) -> bool:
        """Tell whether a fixture gives what kwik's does once the project is converted."""
        analysis = self._analysis
        if spec.use == "await_call":
            given = self._functions_given(fixture)
            return bool(given) and (analysis.to_async | analysis.facts.asynchronous).issuperset(given)
        value = self._symbols.origins.result(fixture)
        rewritten = analysis.factory_sites.keys() | analysis.maker_calls.keys()
        is_async = value.state == State.ASYNC and analysis.facts.uses.sites_of(value) <= rewritten
        return is_async or self._passes_on(fixture)

    def _is_settled(self, fixture: RawFunction, spec: FixtureSpec) -> bool:
        """Tell whether a fixture is one of 2.0 as it stands: it gives what kwik's does."""
        symbols = self._symbols
        if spec.use == "await_call":
            given = self._functions_given(fixture)
            return bool(given) and all(symbols.functions[function].is_async for function in given)
        value, passes_on = symbols.origins.result(fixture), self._passes_on(fixture)
        can_await = symbols.functions[fixture.name].is_async
        # It may make what it gives of the engine that it requests, as ``rolled_back_session(engine)`` does.
        needs = value.conditions - {Handed(fixture.name)} if can_await else value.conditions
        is_async = passes_on or (value.state == State.ASYNC and not needs)
        # Nothing shows whether what it does with the one of kwik is written for 2.0, unless it can await.
        return is_async and (can_await or not passes_on)

    def _is_refused(self, fixture: RawFunction | None) -> bool:
        """Tell whether a fixture gives a session that kwik's ``client`` refuses, and that is an async one by now."""
        if fixture is None:
            return False
        given = [(value, fixture.scope) for value in (*fixture.yielded, *fixture.returned)]
        for node, scope in given:  # it grows
            match node:
                case libcst.Name(value=name):
                    for binding in self._symbols.possible_bindings(name, scope)[1]:
                        match binding:
                            case Entered(context=value, scope=at) | Assigned(value=libcst.Call() as value, scope=at):
                                # ``with session as session`` leads to itself.
                                given += [] if (value, at) in given else [(value, at)]
                case libcst.Call(func=func) if self._symbols.resolve(func, scope) in MADE_OTHERWISE:
                    return True
        return False

    def _is_used_by_async(self, fixture: FixtureAt) -> bool:
        """Tell whether something async gets a fixture, or nothing in sight gets it: a fake for sync code is right."""
        symbols, is_got = self._symbols, False
        for name, info in symbols.functions.items():
            raw = symbols.raw_functions[info.scope]
            if not symbols.is_run_by_pytest(raw) or fixture not in symbols.fixtures_filling(raw, fixture.name):
                continue
            requested = {*self.graph.requests(name)}
            requested.update(*(symbols.names_asked(raw, call) or () for call in raw.asked))
            of_kwik = {one.kwik for other in requested for one in self.graph.filling(name, other) if one is not None}
            is_for_kwik = any(fixture.name in _requested_by(one) for one in of_kwik if one is not None)
            is_got |= is_for_kwik or fixture.name in requested
            if is_for_kwik or (fixture.name in requested and name in self._awaiting):
                return True
        return not is_got

    def _builds_client(self, fixture: FixtureAt) -> bool:
        """Tell whether a fixture makes the client of the tests by hand."""
        function, symbols = fixture.function, self._symbols
        return (
            fixture.name == names.CLIENT
            and function is not None
            and any(
                symbols.is_subclass(symbols.resolve(site.node.func, site.scope) or "", cls)
                for site in self._analysis.facts.graph.code.calls
                if site.scope is function.scope
                for cls in names.TEST_CLIENTS
            )
        )
