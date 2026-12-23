"""
What tests give to code that stays sync: a session of 2.0 is async, and such code cannot await it.

A test is followed from what its fixtures give it to the functions that stay sync and use a session, through helpers and
what fixtures return. What such a function gets there is one of three:

- a sync session, or an object that is made in sight, as a fake or a mock: the test is right as it is;
- an async session, or an object that has one: the test cannot be right;
- not known, as an item of a list or an attribute that is set on an object: it may be the session that a fixture gives.

What is passed carries marks of that among its conditions, which the origins of a value keep: also a part of it, or what
is made of it, comes from the same fixtures.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.contexts import CALLED, consumer_of
from kwik_migrate.convert.inference import argument, without_subscript
from kwik_migrate.convert.scopes import LOCALS
from kwik_migrate.convert.untyped import awaitable_name
from kwik_migrate.convert.uses import call_in_thread, given_to, handed_to
from kwik_migrate.convert.values import ASYNC, NONE, PLAIN, UNTOLD, Holds, Passed, State
from kwik_migrate.convert.values import Site as FactorySite

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator
    from collections.abc import Set as AbstractSet

    from kwik_migrate.convert.fixpoint import Facts
    from kwik_migrate.convert.origins import Given
    from kwik_migrate.convert.scopes import RawFunction, Scope
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.convert.symbols import SymbolIndex
    from kwik_migrate.convert.uses import CallSite
    from kwik_migrate.convert.values import Need, Value

    Marks = frozenset[Need]
    Reading = tuple[Scope, Given, Marks]
    """A function to read, with what it is given and the fixtures that what it defines itself comes from."""

MAX_CALLS = 512
"""How many calls of functions are followed from a test; past the limit, what they get is not known."""
GIVEN = Passed(("given",))
"""Marks an async session, and what comes from one."""
DOUBTFUL = Passed(("not known",))
"""Marks what may be one."""
APART = Passed(("apart",))
"""Marks what is none, for what is made of it."""
OWN = Passed(("own",))
"""Marks a session that the test makes itself, out of nothing async: it stays a sync one when the test is left."""
FROM = "from the fixture"
"""The first part of a mark with the name of a fixture."""


@dataclass(frozen=True)
class Arrival:
    """An async session that a test or fixture gives to code that stays sync."""

    function: str
    """The function that uses it."""
    is_certain: bool
    """Whether it is one; otherwise it may be, and that is not known."""
    through: tuple[str, ...]
    """The fixtures that it comes through, by the names that the test asks for them by."""
    others: tuple[str, ...] = ()
    """Those of the other fixtures whose session the test itself uses: they have to give a sync one as well."""
    calls: tuple[str, ...] = ()
    """What else the test calls: some of it may be a coroutine."""
    is_own: bool = False
    """Whether the test makes all of it itself, on a connection of its own, which only sees what others commit."""
    sharing: tuple[str, ...] = ()
    """Those of the ``calls`` that get a session which the test makes: what they write is there for the sync code."""


class SyncCodeReader:
    """Follows the async objects of a test to a function that stays sync."""

    def __init__(self, facts: Facts, rewritten: AbstractSet[CallSite], stay: AbstractSet[str]) -> None:
        """Look for the functions that ``stay`` sync; a session is async when its factories are ``rewritten``."""
        self._facts, self._symbols, self._rewritten, self._stay = facts, facts.symbols, rewritten, stay
        self._test = ""
        """The test that is read."""
        graph, uses = facts.graph, facts.uses
        self._callees: dict[libcst.CSTNode, dict[str, None]] = {}
        for edge in graph.edges:
            is_read = edge.kind == "implicit" and isinstance(edge.node, libcst.Attribute)
            if edge.node not in uses.in_run_sync and (is_read or edge.kind in {"call", "unproven", "thread"}):
                self._callees.setdefault(edge.node, {})[edge.callee] = None
        self._handed: dict[libcst.CSTNode, list[str]] = {}
        """The functions that a call is given and calls, as in ``map(read, sessions)``."""
        for reference in graph.references:
            if reference.receiver is not None and consumer_of(reference, self._symbols) in CALLED:
                self._handed.setdefault(reference.receiver, []).append(reference.function)
        self._sites: dict[Scope, list[Site[libcst.Call] | Site[libcst.Attribute]]] = {}
        for site in (*graph.code.calls, *graph.code.reads):
            if site.node in self._callees or site.node in self._handed:
                self._sites.setdefault(site.scope, []).append(site)
        self._used: dict[Scope, list[tuple[libcst.BaseExpression, str | None, Scope]]] = {}
        """
        What the code of a function uses as a session, the method when nothing but its name says so, and where it is.

        What a function is given is used in its closures as well.
        """
        self._find_used()

    def _find_used(self) -> None:
        code, stay = self._facts.graph.code, self._stay
        for site in code.calls:
            func = site.node.func
            if isinstance(func, libcst.Attribute) and site.scope.name in stay and site.node not in code.awaited:
                self._used.setdefault(site.scope, []).append((func.value, func.attr.value, site.scope))
        for use in self._facts.uses.uses:
            if use.is_of_session and not use.is_done:
                node, inside = use.code.node, use.code.scope
                is_method = isinstance(node, libcst.Call) and isinstance(node.func, libcst.Attribute)
                outer = (raw.scope for name in sorted(use.takes & stay) for raw in self._symbols.definitions_of(name))
                for scope in (*([inside] if use.holder in stay else []), *outer):
                    self._used.setdefault(scope, []).append((node.func.value if is_method else node, None, inside))

    def arrival(self, test: RawFunction, nearest: str) -> Arrival | None:
        """
        Return what arrives in functions that stay sync because of a test or fixture, None when that is nothing.

        ``nearest`` is one that the calls of the test lead to, whatever they pass.
        """
        leading = self._facts.fixtures.leading_to_session(test.name)
        self._test = test.name
        start = self._requested(test, leading)
        pending: deque[Reading] = deque([(test.scope, start, frozenset())])
        seen: dict[Reading, None] = {}
        found: list[tuple[str, Marks]] = []
        while pending and len(seen) < MAX_CALLS:
            reading = pending.popleft()
            if reading not in seen:
                seen[reading] = None
                scope, given, _ = reading
                found += ((scope.name, marks) for marks in self._arriving(scope, given))
                pending += self._following(reading)
        if any(reading not in seen for reading in pending):
            found.append((nearest, frozenset({DOUBTFUL})))
        found = [(function, marks) for function, marks in found if leading or DOUBTFUL not in marks]
        if not found:
            return None
        certain = [function for function, marks in found if DOUBTFUL not in marks]
        # When nothing says where it comes from: from a session, an object or function with one, or what may have one.
        sessions = {name for name, value in start if GIVEN in _marks(value) and value.kind != names.SESSIONMAKER}
        others = sessions or {name for name, value in start if GIVEN in _inside(value)} or {*leading}
        is_own = all(OWN in marks for _, marks in found)
        through = _fixtures_of(*(mark for _, marks in found for mark in marks)) or (set() if is_own else others)
        used, calls = self._others(test, start, through, leading)
        named = [param.name.value for _, param in test.parameters]
        named += sorted((through | used) - {*named})
        return Arrival(
            certain[0] if certain else found[0][0],
            is_certain=bool(certain),
            through=tuple(name for name in named if name in through),
            others=tuple(name for name in named if name in used - through),
            calls=tuple(dict.fromkeys(name for name, _ in calls)),
            is_own=is_own,
            sharing=tuple(dict.fromkeys(name for name, node in calls if self._gets_own(node, test.scope, start))),
        )

    def _others(
        self, test: RawFunction, start: Given, through: AbstractSet[str], leading: Iterable[str]
    ) -> tuple[set[str], list[tuple[str, libcst.CSTNode | None]]]:
        """
        Return the fixtures whose session a test itself uses, and what it calls, with the calls: see ``Arrival``.

        ``leading`` are the fixtures that lead to an async session: what the test does with one that it asks for by
        name is not known, so it counts as used.
        """
        facts, calls = self._facts, list[tuple[str, libcst.CSTNode | None]]()
        used = {one for one in self._asked(test) if one in leading}

        def fixtures(node: libcst.BaseExpression) -> set[str]:
            return _fixtures_of(*self._marks_in(node, test.scope, start))

        inner = [name for name in facts.by_holder if name.startswith(f"{test.name}.{LOCALS}.")]
        for use in (use for name in (test.name, *inner) for use in facts.by_holder.get(name, ())):
            if use.is_done:
                continue
            node = use.code.node
            func, given = (node.func, given_to(node)) if isinstance(node, libcst.Call) else (node, [node])
            # A function in the test sees the same variables, but for its own.
            if use.kind not in {"kwik", "project"}:
                used = used.union(*map(fixtures, given))
            # What a fixture returns comes with the sync session as well.
            elif f".{LOCALS}." not in use.target or through.isdisjoint(fixtures(func)):
                calls.append((use.target, node))
        calls += [(edge.callee, edge.node) for edge in facts.graph.edges_from(test.name) if edge.kind == "unproven"]
        calls += [(one.function, one.call) for one in facts.fixtures.passed_on if one.holder == test.name]
        calls += [(one, None) for call in test.asked for one in facts.fixtures.unnamed.get(call, ())]
        return used, calls

    def _gets_own(self, node: libcst.CSTNode | None, scope: Scope, given: Given) -> bool:
        """Tell whether a call in the code of a test gets a session that the test makes, itself or in an object."""
        passed = given_to(node) if isinstance(node, libcst.Call) else []
        values = (self._symbols.origins.value_for(one, scope, given) for one in passed)
        return any(OWN in _inside(self._settled(one, frozenset(), is_ours=True)) for one in values)

    # -- what is passed ----------------------------------------------------------------------------------------

    def _requested(self, test: RawFunction, leading: Iterable[str]) -> Given:
        """Return what pytest gives a test or fixture, by parameter, with the fixture that each comes from."""
        requested, found = self._symbols.fixture_parameters(test), []
        asked = self._asked(test)
        for name in (param.name.value for _, param in test.parameters):
            if name == test.scope.self_name:
                continue  # its class says what it has
            value = self._symbols.origins.value(libcst.Name(name), test.scope) if name in requested else PLAIN
            sources, is_open = asked if name == names.REQUEST else [name], _is_open(value)
            marks = frozenset(Passed((FROM, one)) for one in sources if one in leading)
            if is_open and sources and not marks:
                value = value.needing([APART])
            found.append((name, self._settled(value, marks, is_ours=True)))
        return tuple(found)

    def _asked(self, test: RawFunction) -> list[str]:
        """Return the fixtures that ``getfixturevalue`` gives a test: for a name that is not known, the session."""
        return [one for call in test.asked for one in self._symbols.names_asked(test, call) or ("session",)]

    def _settled(self, value: Value, source: Marks, *, is_ours: bool) -> Value:
        """
        Return a value as a function gets it, with marks in the place of its conditions.

        ``source`` are those of the code that passes it. When that is not one of ours, of the tests, only what a test
        gave it counts: the others have marks of their own.
        """
        marks = _marks(value)
        if value.given is not None or value.item is not None:
            given = value.given and tuple((n, self._settled(one, source, is_ours=is_ours)) for n, one in value.given)
            item = value.item and self._settled(value.item, source, is_ours=is_ours)
            # What a constructor is given by position has no name there, and is only known to be in the object.
            own = marks.difference(*map(_marks, _parts(value)))
            return replace(value, conditions=own, given=given, item=item)
        factories = self._facts.uses.sites_of(value)
        if (marks == {APART} and not factories) or not (_is_open(value) or value.state == State.ASYNC):
            return replace(value, conditions=frozenset({APART}))
        if not is_ours and not marks:
            return PLAIN
        marks = (marks | source) - {APART}
        if value.state != State.ASYNC or value.kind == UNTOLD:
            return ASYNC.needing({*marks, DOUBTFUL})
        if is_ours and GIVEN not in marks and not (factories <= self._rewritten or self._is_on_async(value)):
            return PLAIN.needing([APART])
        own = {OWN} if not marks and self._is_own(value) else frozenset()
        # What is not known stays so when it is passed on again: it may be a part of an object that is no session.
        return replace(value, conditions=marks if DOUBTFUL in marks else marks | {GIVEN} | own)

    def _given_to_factories(self, value: Value) -> list[Value]:
        """Return the async objects that the factories a value comes from are given."""
        made = [need for need in value.conditions if isinstance(need, FactorySite)]
        given = [self._symbols.origins.value(arg.value, need.scope) for need in made for arg in need.call.args]
        return [one for one in given if one.state == State.ASYNC]

    def _is_on_async(self, value: Value) -> bool:
        """Tell whether a factory that a value comes from stays sync, and is given what is or becomes async."""
        return any(self._facts.uses.sites_of(one) <= self._rewritten for one in self._given_to_factories(value))

    def _is_own(self, value: Value) -> bool:
        """Tell whether the test that is read makes a session with factories of its own alone."""
        made = [need.scope.name for need in value.conditions if isinstance(need, FactorySite)]
        inside = all(f"{name}.".startswith(f"{self._test}.") for name in made)
        return bool(made) and inside and all(map(self._facts.uses.sites_of, self._given_to_factories(value)))

    def _following(self, reading: Reading) -> Iterator[Reading]:
        """Yield the functions that the code of a function runs, with what each is given."""
        scope, given, _ = reading
        for site in self._sites.get(scope, ()):
            node = site.node
            behind = self._marks_in(node.func if isinstance(node, libcst.Call) else node.value, scope, given)
            for function in self._functions(self._callees.get(node, ())):
                yield from self._reading(function, self._passed(function, node, scope, given, behind), reading, behind)
            for function in self._functions(self._handed.get(node, ())):
                # It is called with what the call is given, or with the items of that.
                marks = self._marks_in(node, scope, given)
                value = (ASYNC if GIVEN in marks else NONE).needing(marks)
                yield from self._reading(
                    function, {param.name.value: value for _, param in function.parameters}, reading, behind
                )

    def _reading(
        self, function: RawFunction, values: dict[str, Value], caller: Reading, behind: Marks
    ) -> Iterator[Reading]:
        """Yield a function to read with ``values``: one of ours, or any that these may give a session."""
        scope, own = function.scope, function.scope.self_name
        is_ours = self._is_ours(scope)
        if is_ours and own in values and _is_open(values[own]):
            del values[own]  # its class says what it has
        settled = [(n, self._settled(one, caller[2], is_ours=self._is_ours(caller[0]))) for n, one in values.items()]
        # A function that is defined around the call sees the variables there.
        around, hidden = caller[0], {param.name.value for _, param in function.parameters}
        while around.kind == "function" and around.parent is not None and around is not function.enclosing:
            hidden |= {param.name.value for _, param in self._symbols.raw_functions[around].parameters}
            around = around.parent
        if around.kind == "function":
            settled += [(name, value) for name, value in caller[1] if name not in hidden]
        if is_ours:
            # What a function uses of the fixture that defines it comes from there.
            is_inner = function.enclosing.kind == "function"
            yield scope, tuple(settled), frozenset(filter(_fixtures_of, behind) if is_inner else ())
        elif kept := tuple((name, value) for name, value in settled if not _inside(value) <= {APART}):
            yield scope, kept, frozenset()

    def _functions(self, callees: Iterable[str]) -> Iterator[RawFunction]:
        """Yield what a call may run: a function, one that overrides it, or a wrapper of its decorator."""
        graph = self._facts.graph
        behind = [name for one in callees for name in (one, *graph.overrides.get(one, ()))]
        for name in dict.fromkeys(name for one in behind for name in (one, *graph.wrappers.get(one, ()))):
            yield from self._symbols.definitions_of(name, rebound=True)

    def _passed(
        self, function: RawFunction, node: libcst.Call | libcst.Attribute, scope: Scope, given: Given, behind: Marks
    ) -> dict[str, Value]:
        """Return what a call, or the read of a property, gives the parameters of a function."""
        origins, own = self._symbols.origins, function.scope.self_name
        if isinstance(node, libcst.Attribute):
            return {} if own is None else {own: origins.value_for(node.value, scope, given)}
        call = call_in_thread(node, scope, self._symbols) or node
        values = dict(origins.passed(function, call, scope, given))
        if own is not None and function.node.name.value == "__init__" and values.get(own) == PLAIN:
            values[own] = origins.value_for(call, scope, given)
        by_place = [None] * (own is not None) + [arg.value for arg in call.args if arg.keyword is None]
        by_name = {arg.keyword.value: arg.value for arg in call.args if arg.keyword is not None}
        is_open = any(arg.star for arg in call.args)
        for place, (kind, param) in enumerate(function.parameters):
            name = param.name.value
            if param.default is not None and not (is_open or place < len(by_place) or name in by_name):
                values[name] = origins.value(param.default, function.enclosing)
            elif not kind.startswith("var_"):
                values.setdefault(name, NONE.needing(behind))  # the call does not show it
                given_as = by_name.get(name) or next(iter(by_place[place : place + 1]), None)
                if given_as is not None and not is_open and self._is_literal(given_as, scope):
                    values[name] = PLAIN.needing([APART])
        return values

    def _is_literal(self, node: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether an expression is a text or number that is written out, or a variable that only holds such."""
        if not isinstance(node, libcst.Name) or node.value in {"True", "False"}:
            return isinstance(node, libcst.Name | libcst.BaseString | libcst.BaseNumber)
        _, bindings = self._symbols.possible_bindings(node.value, scope)
        values = [getattr(binding, "value", None) for binding in bindings]
        return bool(values) and all(isinstance(one, libcst.BaseString | libcst.BaseNumber) for one in values)

    # -- what is done with it ----------------------------------------------------------------------------------

    def _arriving(self, scope: Scope, given: Given) -> Iterator[Marks]:
        """Yield the marks of what the code of a function that stays sync uses as a session because of a test."""
        for expression, method, inside in self._used.get(scope, ()):
            value = self._symbols.origins.value_for(expression, inside, given)
            marks = _marks(value)
            if not marks and scope.name in handed_to(value, inside.name):
                marks = frozenset().union(*(_marks(one) for _, one in given))  # it is one of these
            if not marks:  # an object in the place of a session may use the one that it has
                inner = (_marks(one) for _, one in value.given or ())
                marks = next((one | {DOUBTFUL} for one in inner if GIVEN in one), marks)
            is_certain = value.state == State.ASYNC and DOUBTFUL not in marks
            # The name of a method says little of an object that may be any other.
            is_told = is_certain or (method not in names.CONTAINER_METHODS and any(map(_fixtures_of, marks)))
            if not marks <= {APART} and (
                method is None
                or (is_told and awaitable_name(method, value.kind, self._symbols, is_entered=False) is not None)
            ):
                yield marks

    def _marks_in(self, expression: libcst.BaseExpression, scope: Scope, given: Given) -> Marks:
        """Return the marks of what an expression gives, with those of what is inside the object."""
        return _inside(self._symbols.origins.value_for(expression, scope, given))

    def _is_ours(self, scope: Scope) -> bool:
        """Tell whether a function is one of the tests, but for those that stay sync."""
        return scope.module in self._facts.test_modules and scope.name not in self._stay


def context_session(site: Site[libcst.Call], symbols: SymbolIndex) -> Value | None:
    """Return what a call gives a ``Context`` of kwik as its session: None for another call, and for a fake or None."""
    session = argument(site.node, 0, names.CONTEXT_SESSION)
    cls = symbols.resolve(without_subscript(site.node.func), site.scope) or ""
    if session is None or not symbols.is_subclass(cls, names.CONTEXT):
        return None
    value = symbols.origins.value(session, site.scope)
    return value if value.state == State.ASYNC or value.is_sync or _is_open(value) else None


def _marks(value: Value) -> Marks:
    """Return what is marked of a value, without the factories that it comes from."""
    return frozenset(one for one in value.conditions if isinstance(one, Passed))


def _inside(value: Value) -> Marks:
    """Return what is marked of a value and of what the object was made from."""
    return _marks(value).union(*map(_inside, _parts(value)))


def _parts(value: Value) -> list[Value]:
    """Return what an object was made from, and what any item of a container is."""
    return [*(one for _, one in value.given or ()), *([] if value.item is None else [value.item])]


def _fixtures_of(*marks: Need) -> set[str]:
    """Return the names of the fixtures in marks."""
    return {mark.path[1] for mark in marks if isinstance(mark, Passed) and mark.path[0] == FROM}


def _is_open(value: Value) -> bool:
    """Tell whether nothing is known of a value: it is no session, no object made in sight, and not None."""
    is_none = value.state == State.NONE and value.holds == Holds.NO
    is_made = value.given is not None or value.item is not None
    return not is_made and value.state != State.ASYNC and not (value.is_sync or is_none)
