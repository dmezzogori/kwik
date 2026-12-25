"""
The calls that may give a coroutine and that neither the resolver nor the analysis explains.

What counts as one, and what is not seen, is in the docstring of ``report_calls``, which makes the entries.
"""

from __future__ import annotations

from dataclasses import astuple, dataclass, replace
from functools import cached_property
from itertools import chain
from typing import TYPE_CHECKING

import libcst
import libcst.matchers as m

from kwik_migrate.convert import names, signatures
from kwik_migrate.convert.called import Called, find_called
from kwik_migrate.convert.callers import find_callers, given_away
from kwik_migrate.convert.contexts import VARIANT
from kwik_migrate.convert.coroutines import Coroutines
from kwik_migrate.convert.hidden_names import HiddenNames, root_of
from kwik_migrate.convert.inference import PROPERTIES, WITHOUT_MEMBERS
from kwik_migrate.convert.markers import DEPENDENCY, functions_of_kwik
from kwik_migrate.convert.receivers import SESSION_NAMES, ReceiverReader
from kwik_migrate.convert.resolve import Resolved, resolve_call
from kwik_migrate.convert.scopes import LOCALS, Defined, Entered, Imported, Received
from kwik_migrate.convert.symbols import FunctionInfo
from kwik_migrate.convert.sync_objects import value_behind
from kwik_migrate.convert.tables import names_in
from kwik_migrate.convert.uses import CallSite

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Sequence

    from kwik_migrate.convert.analysis import Analysis
    from kwik_migrate.convert.callables import Thing
    from kwik_migrate.convert.calls import ValueReference
    from kwik_migrate.convert.inference import Parameter
    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.sites import Site

    Kind = tuple[tuple[Parameter, ...] | None, bool, bool]
    """The parameters of a function, None when they are not known, and whether it is of a store and of the tests."""

STORES = (names.STORE_PROTOCOL, "kwik.auth.memory.InMemoryAuthSessionStore")
"""The stores of auth sessions of kwik."""
STORE_METHODS = frozenset({"create", "get", "update", "rotate", "revoke"})
"""The methods that every store has."""
STORE_NAMES = ("store", "sessions")
"""How the names of what holds a store of auth sessions end."""
SESSION = "AsyncSession"
"""The class of a session in the API table, and in the names of the coroutines that a call may give."""
RUN_STATEMENTS = frozenset({"execute", "scalars"})
"""The methods of a session that give a result, which is read without awaiting anything."""
CLOSING = frozenset({"close", "flush"})
"""The methods of a session that files, clients and many other objects have as well."""


@dataclass(frozen=True, eq=False)
class Found:
    """A call with the coroutines it may give: they are ``known``, or only have its name and fit its arguments."""

    called: Called
    targets: tuple[str, ...]
    is_known: bool
    is_already: bool
    """Each of the functions is ``async def`` already, because of another conversion before."""


class UnresolvedCalls:
    """Finds the calls of an analysis that nothing explains."""

    def __init__(self, analysis: Analysis) -> None:
        """Answer for the project of an analysis."""
        self._analysis = analysis
        self._facts = analysis.facts
        self._symbols = analysis.facts.symbols
        self._graph = analysis.facts.graph
        self._code = analysis.facts.graph.code
        self.reader = ReceiverReader(self._symbols, self._code, find_callers(analysis))
        """What finds what the objects of the calls may be."""
        self._offloads = {*analysis.offload_sites, *(item.site for item in analysis.blocked)}
        """The calls that the analysis rewrites because of what they run in a thread, or reports."""
        self._values = {reference.node for _, reference in self._facts.method_values}
        """The methods of kwik and of sessions that are named: the analysis follows them, or reports them."""
        self._explained = {
            *analysis.await_sites,
            *analysis.enter_sites,
            *analysis.run_sites,
            *analysis.maker_calls,
            *self._offloads,
        }
        """The places that the analysis awaits, leaves for a reason, or reports."""
        self._blocked = analysis.blocked
        reported = {(item.site, item.target) for item in analysis.blocked if item.entry is not None}
        self._reported = {(item.holder, item.target) for item in analysis.blocked if item.code is not None}
        """What the entries of the analysis are about, by the code that they name."""
        self._told = {
            one.node
            for one in self._graph.references
            if (CallSite(one.module, *astuple(one.span)), one.function) in reported
        }
        """The names of functions that have an entry where they are, as values."""
        self._reported_values = {
            one.function
            for one in self._graph.references
            if self._symbols.functions[one.function].class_name is None and one.node in self._told
        }
        """
        The functions of modules that have an entry where they are named and not called.

        A variable only holds one that is named somewhere, and the entry is about the calls from there too.
        """
        self._to_become_async = {item.within for item in analysis.blocked if item.code in {"CV030", "CV034"}}
        self._to_become_async |= {item.holder for item in analysis.blocked if item.code == "CV054"}
        """The places of the lambdas and generator expressions, and the tests, with an entry for all that is in them."""
        self._in_loop = analysis.to_async | self._facts.asynchronous | analysis.in_event_loop
        self._fates = Coroutines(analysis.facts, analysis.to_async)
        self._given_away = given_away(self._facts)
        self._callees, self._named = self._find_known()
        self._wrapped: dict[libcst.CSTNode, list[str]] = {}
        """The calls that wrappers make of functions that are coroutines already, where they have to change for them."""
        self._hidden = HiddenNames(self._symbols)
        fixtures = (info for info in self._symbols.functions.values() if info.pytest_role == "fixture")
        raws = (self._symbols.raw_functions[info.scope] for info in fixtures)
        self._given_by_fixtures = {value for raw in raws for value in self._facts.uses.held.given_by(raw)}
        self._find_converted()

    def _find_converted(self) -> None:
        """
        Find the functions that are coroutines because of a conversion, and all that count by their names.

        One that awaits what may be such a coroutine is one too: somebody corrected it by hand, as an entry says. So is
        one that reads or enters what a generator among them gives.
        """
        conversions = self._facts.conversions
        left = [*find_called((s for s in self._code.calls if s.caller in self._facts.asynchronous), self._symbols)]
        corrected: set[str] = set()
        while True:
            self._before = conversions.with_corrected(corrected)
            self._coroutines = self._find_coroutines(self._before)
            self._dependencies = self._find_dependencies()
            left = [called for called in left if called.site.caller not in self._before]
            found = {one.site.caller for one in left if self._possible(one) and conversions.is_awaited(one)}
            if not found:
                break
            corrected |= found
        self._coroutines = self._find_coroutines(filter(self._is_already, self._before))
        self._dependencies = self._find_dependencies()
        for name in sorted(filter(self._is_already, self._before)):
            for around in self._facts.uses.decorators.of(self._symbols.functions[name]).around:
                for call in around.calls:
                    self._wrapped.setdefault(call, []).append(name)

    @cached_property
    def found(self) -> tuple[Found, ...]:
        """Each call that may give a coroutine, and that nothing explains."""
        return tuple(self._find())

    @cached_property
    def dropping(self) -> frozenset[str]:
        """The functions and other code that certainly drop what a function gives that is a coroutine already."""
        return frozenset(one.called.site.caller for one in self.found if one.is_known and one.is_already)

    def _find(self) -> Iterator[Found]:
        # The analysis awaits what a function of a fixture gives, or reports it, when that becomes a coroutine now.
        of_fixtures = self._facts.fixtures.calls
        settled: set[libcst.CSTNode] = {node for node, name in of_fixtures.items() if not self._is_already(name)}
        settled |= self._code.awaited
        # ``@x.get("/")`` gives a decorator, and no coroutine.
        settled |= {site.node for site, _ in self._code.decorators}
        # What gives the function of a marker to ``partial`` is no call that drops its coroutine: this one is.
        partials = (Called(site, site.node, site) for site in self._code.calls if self._runs_partial(site))
        for called in chain(find_called(self._code.calls, self._symbols), partials):
            if called.runs is None and called.outer.node in settled:
                continue
            targets, is_known = self._targets(called)
            if not targets or self._is_explained(called) or self._is_run(called, targets):
                continue
            if self._is_told(called) or (is_known and self._is_followed(called, targets)):
                continue
            if self._hidden.is_behind(called.func, called.site.scope) or self._is_made_by_value(called):
                continue
            if self._is_awaited_from_lambda(called) or (is_known and self._is_part_of_entry(called.site)):
                continue
            is_already = all(map(self._is_already, targets))
            # An async session gives coroutines in 2.0 code that nobody has to convert. In what a fixture gives, nothing
            # here follows them.
            is_of_session = all(name.startswith(f"{SESSION}.") for name in targets)
            is_of_session = is_of_session and called.outer.node not in self._given_by_fixtures
            if not self._may_be_right(called, is_already=is_already or is_of_session):
                yield Found(called, tuple(targets), is_known=is_known, is_already=is_already)

    def _runs_partial(self, site: Site[libcst.Call]) -> bool:
        """Tell whether a call is ``partial(...)(...)`` of a function that a ``Depends`` has."""
        func = site.node.func
        is_partial = isinstance(func, libcst.Call) and self._symbols.resolve(func.func, site.scope) == names.PARTIAL
        return is_partial and site.node in self._facts.fixtures.calls

    def _targets(self, called: Called) -> tuple[list[str], bool]:
        """Return the coroutines that a call may give, and whether it is known that it gives one of them."""
        known = (self._callees if called.runs is None else self._named).get(called.site.node, ())
        if known and all(map(self._is_command, known)):
            return [], False
        if self._is_variable(called.func, called.site.scope):
            known = [name for name in known if name not in self._reported_values]
        if lost := [name for name in known if self._is_already(name) and self.is_lost_in_thread(name)]:
            return lost, True
        already = [name for name in known if self._is_already(name) and self._gives_coroutine(name)]
        if already:
            is_known = called.site.node in self._facts.fixtures.calls or called.site.node in self._passed_on
            return already, is_known or self._resolved(called) is not None
        if called.outer.node in self._wrapped:
            return self._wrapped[called.outer.node], True
        if not called.is_written and (found := self._resolved(called)) is not None:
            return self._certain(called, found), True
        targets = self._possible(called)
        is_other = bool(targets) and called.is_written and self._resolved(called) is not None
        return [] if is_other else targets, False

    def is_lost_in_thread(self, name: str) -> bool:
        """Tell whether a decorator has a thread call a function of the project, which loses its coroutine."""
        info = self._symbols.functions.get(name)
        return info is not None and self._facts.uses.decorators.of(info).in_thread

    def place_of(self, site: Site[libcst.CSTNode]) -> CallSite:
        """Return the place of some code."""
        return CallSite(site.module, *astuple(self._symbols.span_of(site.module, site.anchor)))

    def _is_explained(self, called: Called) -> bool:
        """Tell whether the analysis says what becomes of a call, or leaves the whole function around it alone."""
        analysis, caller = self._analysis, called.site.caller
        if caller in analysis.excluded or analysis.is_in_left_task(caller) or analysis.is_in_left_test(caller):
            return True
        if called.runs is not None and called.site.node in self._values:
            return True
        known = self._named.get(called.site.node, ()) if called.runs == "later" else ()
        if any((called.site.caller, name) in self._reported for name in known):
            return True  # where the ``partial`` is called or given
        if not self._analysis.of_kept.isdisjoint((called.site.node, called.func)):
            return True  # where the function that it calls is kept
        return self.place_of(called.outer) in self._offloads or self.place_of(called.site) in self._explained

    def _is_part_of_entry(self, site: Site[libcst.BaseExpression]) -> bool:
        """
        Tell whether a call is in something that has to become async for another coroutine, which has an entry.

        The first conversion makes one entry for all of them. Once that is done by hand, the call has its own.
        """
        places = (CallSite(site.module, *astuple(self._symbols.span_of(site.module, node))) for node in site.within)
        is_in_test = site.caller in self._to_become_async and not self._analysis.can_await(site.owner)
        return is_in_test or not self._to_become_async.isdisjoint(places)

    def _is_told(self, called: Called) -> bool:
        """
        Tell whether something else says what to do, or that nothing is.

        The special rewrites speak of a transaction that it ends, of a listener that it is in and of a scoped session,
        and the tests of a request of kwik's client, and of what they put in the place of something else.
        """
        analysis, site = self._analysis, called.outer
        if site.node in analysis.patches.settled or self._facts.fixtures.is_request(called.func, called.site.scope):
            return True
        if analysis.scoped_sessions.is_use(called.call, called.site.scope):
            return True
        return analysis.held_managers.is_end_of_reported(site) or analysis.listeners.replaced.has(site)

    def _is_awaited_from_lambda(self, called: Called) -> bool:
        """Tell whether what a lambda gives is awaited: by a function that gets it, or where a table has it."""
        site = called.outer
        around = site.within[-1] if site.within else None
        if not isinstance(around, libcst.Lambda) or around.body is not site.node:
            return False
        given, calls = self._facts.references.given_lambda(around), self._facts.references.tables.calls_of(around)
        if given is not None:
            return given[0].handling == "awaited"
        return bool(calls) and all(self._fates.is_used(one.node, one.module, one.caller) for one in calls)

    def _is_made_by_value(self, called: Called) -> bool:
        """Tell whether a factory of kwik that is a value makes the object: until that is another one, it is sync."""
        passed, func, scope = self._analysis.passed_factories, called.func, called.site.scope
        if not passed or not isinstance(func, libcst.Attribute):
            return False
        starts = [(func.value, scope)]
        if isinstance(root := root_of(func), libcst.Name):
            _, bindings = self._symbols.possible_bindings(root.value, scope)
            starts += [(binding.context, binding.scope) for binding in bindings if isinstance(binding, Entered)]
        behind = self._analysis.transactions.flow.behind(*starts)
        # What a call is given counts too, as in ``staticmethod(create_session)``.
        values = [(node, at.module) for node, at in behind]
        values += [(arg.value, module) for node, module in values if isinstance(node, libcst.Call) for arg in node.args]
        return any(CallSite(module, *astuple(self._symbols.span_of(module, node))) in passed for node, module in values)

    def _is_followed(self, called: Called, targets: Sequence[str]) -> bool:
        """
        Tell whether what is done with a ``partial`` is known: what gets it has an entry, or a fixture gives it.

        The graph of the fixtures has what calls or keeps what one gives, but for the methods of a session.
        """
        if called.runs != "later":
            return False
        if called.outer.node in self._given_by_fixtures:
            return not any(name.startswith(f"{SESSION}.") for name in targets)
        place = self.place_of(called.outer)
        return any(item.target in targets and item.site.has(place) for item in self._blocked)

    def _is_run(self, called: Called, targets: Sequence[str]) -> bool:
        """Tell whether something runs what a call gives, and gets from it what it got before the conversion."""
        converted = self._analysis.to_async
        is_run = called.runs is None and called.outer.node in self._facts.uses.run_by
        return is_run and all(name not in converted or self._facts.gives_the_same(name, converted) for name in targets)

    def _is_already(self, name: str) -> bool:
        """Tell whether an earlier conversion has made a function of the project one that gives a coroutine."""
        return name in self._before and not self._symbols.functions[name].is_generator

    def _is_command(self, name: str) -> bool:
        """Tell whether the wrapper of a function runs its coroutine in an event loop, and so gives the result."""
        wrappers = self._graph.wrappers.get(name, ())
        return bool(wrappers) and self._facts.starts_loop.issuperset(wrappers)

    def _gives_coroutine(self, name: str) -> bool:
        """Tell whether a call of a function gives its coroutine, whatever its decorators are."""
        return self._facts.uses.decorators.give_coroutine(self._symbols.functions[name])

    def _may_be_right(self, called: Called, *, is_already: bool) -> bool:
        """Tell whether other code awaits the coroutine of a call, or may, when it is given to ``partial``."""
        if called.runs == "later":
            # A table may have it, and then what calls it from there decides.
            kept = self._facts.references.tables.calls_of(called.site.node)
            is_awaited = bool(kept) and all(self._fates.is_used(one.node, one.module, one.caller) for one in kept)
            return is_awaited or (is_already and self._fates.may_be_used(called.outer))
        outer = called.outer
        gives_it = is_already if called.runs is None else called.runs == "items"
        if called.runs == "items" and self._symbols.resolve(outer.node.func, outer.scope) == "builtins.sorted":
            return False  # what it gives are the items
        return gives_it and self._fates.is_used(outer.node, outer.module, outer.caller)

    # -- what is in sight --------------------------------------------------------------------------------------

    def _find_coroutines(self, already: Iterable[str]) -> dict[str, dict[Kind, list[tuple[int, str]]]]:
        """
        Return the functions that become coroutines or are ``already``, by their own name and what is asked of them.

        Each has its place in the order in which they are named: methods come first. Nothing calls tests and fixtures,
        and a function that is defined in another one is out of reach until it is given away.
        """
        symbols, manifest = self._symbols, self._symbols.manifest
        functions = [*self._analysis.to_async, *already]
        definitions = [
            (info.node.name.value, name, signatures.of_function(info))
            for name in sorted(functions, key=lambda name: (symbols.functions[name].class_name is None, name))
            if symbols.functions[name].class_name or LOCALS not in name or name in self._given_away
            for info in symbols.redefinitions.get(name, (symbols.functions[name],))
            if isinstance(info, FunctionInfo) and info.pytest_role is None
        ]
        # The methods of the protocol of a store have the names and parameters of those of the store in memory.
        of_kwik = sorted(symbol.name for symbol in manifest.symbols.values() if symbol.fate == "coroutine")
        in_sight = tuple(f"{module}." for module in symbols.module_scopes)  # as those of kwik itself are
        definitions += [
            (name.rpartition(".")[2], name, signatures.of_kwik(name))
            for name in of_kwik
            if not name.startswith(in_sight)
        ]
        found: dict[str, dict[Kind, list[tuple[int, str]]]] = {}
        for position, (own_name, name, parameters) in enumerate(definitions):
            kind = (parameters, self._is_of_store(name), name in symbols.functions and self._facts.is_test_code(name))
            found.setdefault(own_name, {}).setdefault(kind, []).append((position, name))
        return found

    def _find_known(self) -> tuple[dict[libcst.CSTNode, list[str]], dict[libcst.CSTNode, list[str]]]:
        """
        Return the functions of the project that calls are known to run, and those that names are known to be.

        A method of a protocol stands for that of any class, and a call of a property for one of what it gives.
        """
        callees: dict[libcst.CSTNode, list[str]] = {}
        for edge in self._graph.edges:
            is_property = not PROPERTIES.isdisjoint(self._symbols.functions[edge.callee].decorators)
            if not is_property and not self._is_stub(edge.callee):
                own = callees.setdefault(edge.node, [])
                if edge.kind in {"call", "unproven"}:
                    own.append(edge.callee)
        # No edge leads to a class out of a table: this is for ``TABLE[key](session)()``.
        made = {site.node: classes for site, classes in self._facts.references.tables.made_elsewhere.items()}
        for site in self._code.calls:
            methods = [self._symbols.find_method(cls, "__call__") for cls in made.get(site.node.func, ())]
            if own := [name for name in methods if name in self._symbols.functions]:
                callees[site.node] = own
        named: dict[libcst.CSTNode, list[str]] = {}
        for reference in (*self._graph.references, *self._passed_on.values()):
            if not self._is_stub(reference.function):
                named.setdefault(reference.node, []).append(reference.function)
        return callees, named

    @cached_property
    def _passed_on(self) -> dict[libcst.CSTNode, ValueReference]:
        """The names of fixtures in tests, where the function that the fixture gives, the only one, is given away."""
        found: dict[libcst.CSTNode, list[ValueReference]] = {}
        for reference in self._facts.fixtures.passed_on:
            found.setdefault(reference.node, []).append(reference)
        return {
            node: one[0] for node, one in found.items() if len(one) == 1 and one[0].function in self._symbols.functions
        }

    def _is_stub(self, function: str) -> bool:
        cls = self._symbols.functions[function].class_name
        return cls is not None and self._symbols.is_protocol(cls)

    def _resolved(self, called: Called) -> Resolved | None:
        site, symbols = called.site, self._symbols
        found = resolve_call(
            called.call, module=site.module, function=site.owner, symbols=symbols, manifest=symbols.manifest
        )
        return found if isinstance(found, Resolved) else None

    def _certain(self, called: Called, found: Resolved) -> list[str]:
        """Return the coroutine that a call is proven to give, when it is not written as one that the analysis sees."""
        if found.kind == "project":
            is_coroutine = found.target in self._analysis.to_async or self._is_already(found.target)
        elif found.kind == "kwik":
            is_coroutine = self._symbols.manifest.is_coroutine(found.target)
        else:
            is_coroutine = found.kind == "session_awaitable" and self._is_async_session(called, found)
        target = found.target if found.owner is None else f"{found.owner}.{found.target}"
        return [target] if is_coroutine else []

    def _is_async_session(self, called: Called, found: Resolved) -> bool:
        """Tell whether a session that is known is an async one after the conversion."""
        if called.outer.node in self._facts.uses.in_run_sync:
            return False
        needs = {CallSite(need.module, *astuple(need.span)) for need in found.conditions}
        if needs:
            return needs <= self._analysis.factory_sites.keys() | self._analysis.maker_calls.keys()
        return called.site.caller in self._analysis.in_event_loop

    # -- what a name may be ------------------------------------------------------------------------------------

    def _possible(self, called: Called) -> list[str]:
        """Return the coroutines that a call may give by its name and arguments."""
        found = [*self._functions(called), *self._session_methods(called), *self._of_marker(called)]
        return [name for name in found if called.method not in CLOSING or self._may_close(called, name)]

    def _functions(self, called: Called) -> list[str]:
        """Return those of the functions with the name of a call that it may be."""
        site, func, method = called.site, called.func, called.method
        found = [
            one
            for (parameters, is_of_store, is_of_tests), functions in self._coroutines.get(method, {}).items()
            if parameters is None or signatures.fits(called.call, parameters)
            if not is_of_store or _is_like_store(called.call, func)
            if not is_of_tests or site.module in self._facts.test_modules
            for one in functions
        ]
        if not found:
            return []
        fitting = list(dict.fromkeys(name for _, name in sorted(found)))
        if isinstance(func, libcst.Attribute) and (methods := self._methods_told(func, site.scope)):
            fitting = [name for name in fitting if name in methods]
        if isinstance(func, libcst.Name):
            if any(site.caller in others for others in self._graph.wrappers.values()):
                return []  # what the wrapper of a decorator does with the function is known
            if self._is_variable(func, site.scope):
                fitting = [name for name in fitting if name not in self._reported_values]
        else:
            holders = self.reader.read(func.value, site.scope)
            if holders and not any(self.reader.may_be_of_project(thing, method) for thing in holders):
                return []
            if self._is_result(func.value, site):
                return []
            if self._is_dictionary(func.value, site.scope):  # unless what has the method has items as well
                fitting = [name for name in fitting if self._has_items(name.rpartition(".")[0])]
        callees = self.reader.read(func, site.scope)
        named = {thing.name for thing in callees if thing.kind == "function"}
        if not callees or any(self._may_be_function(thing, method) for thing in callees):
            is_open = isinstance(func, libcst.Name) or method in self._put_in_objects
            return [name for name in fitting if is_open or name in self._kept or not self._is_local(name)]
        return [name for name in fitting if name in named]

    def _of_marker(self, called: Called) -> list[str]:
        """
        Return the dependencies that a call of ``x.dependency`` may run, by its arguments: ``x`` may be a ``Depends``.

        Where it is known what the marker has, the graph of the calls leads there. A test shows by itself what an
        unknown object of its own does.
        """
        site, func = called.site, called.func
        if called.method != DEPENDENCY or not isinstance(func, libcst.Attribute):
            return []
        things = [] if called.runs is None else self._facts.fixtures.things(func, site.scope)
        is_known = site.node in self._callees and not self._may_have_another(site, func.value)
        is_known = is_known or any(one.kind in {"function", "class", "instance"} for one in things)
        if is_known or site.module in self._facts.test_modules:
            return []
        holders = self.reader.read(func.value, site.scope)
        if holders and not any(map(self._may_be_marker, holders)):
            return []
        is_of_kwik = bool(holders) and all(thing.name.startswith("kwik.") for thing in holders)
        found = [] if is_of_kwik else self._dependencies
        of_kwik = names.OF_ROUTERS if is_of_kwik else self._markers_of_kwik
        found = [*found, *((name, signatures.of_kwik(name)) for name in sorted(of_kwik))]
        return [name for name, parameters in found if parameters and signatures.fits(called.call, parameters)]

    def _may_have_another(self, site: Site[libcst.Call], marker: libcst.BaseExpression) -> bool:
        """
        Tell whether a parameter or an attribute may have another marker than those in sight, which all stay sync.

        What comes out of a table of Python is in sight.
        """
        functions, coroutines = self._facts.fixtures.unproven.get(site.node, ()), self._analysis.to_async
        if not functions or any(
            name in coroutines or name not in self._symbols.functions or self._is_already(name) for name in functions
        ):
            return False
        name = marker.value if isinstance(marker, libcst.Name) else ""
        bindings = self._symbols.possible_bindings(name, site.scope)[1]
        if not isinstance(marker, libcst.Attribute) and not any(isinstance(one, Received) for one in bindings):
            return False
        things = [one for one in self.reader.read(marker, site.scope) if not one.name.startswith("builtins.")]
        return any(map(self._may_be_marker, things))

    def _may_be_marker(self, thing: Thing) -> bool:
        """Tell whether something may be a ``Depends``."""
        if thing.kind == "instance":
            return any(self._symbols.is_subclass(thing.name, marker) for marker in names.DEPENDENCY_MARKERS)
        return thing.kind in {"unknown", "made", "outside"}

    @cached_property
    def _markers_of_kwik(self) -> frozenset[str]:
        """The coroutine functions of kwik that a ``Depends`` in the application has, or that it takes out of a type."""
        return functions_of_kwik(self._symbols, self._code) - names.SESSION_GENERATORS

    def _find_dependencies(self) -> list[tuple[str, tuple[Parameter, ...]]]:
        """Return the functions of the application that a ``Depends`` has and that are coroutines, by name."""
        reasons, functions = self._facts.roots.async_reasons, self._symbols.functions
        return [
            (name, signatures.of_function(functions[name]))
            for name in sorted({*self._analysis.to_async, *filter(self._is_already, self._before)})
            if DEPENDENCY in reasons.get(name, ()) and not self._facts.is_test_code(name)
        ]

    def _is_dictionary(self, node: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether a parameter is asked for texts as its keys, and all else that is done with it fits that."""
        function = self._symbols.raw_functions.get(scope)
        name = node.value if isinstance(node, libcst.Name) else ""
        if function is None or not all(isinstance(one, Received) for one in scope.bindings.get(name, [None])):
            return False
        one, body = m.Name(name), function.node.body
        item = m.Subscript(value=one, slice=[m.SubscriptElement(m.Index(m.SimpleString()))])
        method = m.Attribute(value=one, attr=m.MatchIfTrue(lambda attr: hasattr(dict, attr.value)))
        others = method | m.Return(one) | m.StarredDictElement(one) | m.Arg(one, star="**")
        others |= m.ComparisonTarget(m.In() | m.NotIn(), one)
        items, count = len(m.findall(body, item)), sum(used.value == name for used in names_in(body))
        return items > 0 and items + len(m.findall(body, others)) == count

    def _has_items(self, cls: str) -> bool:
        """Tell whether an object of a class of the project may be asked for items, as by a base from elsewhere."""
        symbols = self._symbols
        known = {*symbols.classes, *symbols.manifest.symbols, *WITHOUT_MEMBERS}
        return cls in symbols.classes and any(
            symbols.find_method(one, "__getitem__") or not known.issuperset(symbols.mro(one))
            for one in symbols.family(cls)
        )

    def _methods_told(self, func: libcst.Attribute, scope: Scope) -> set[str]:
        """Return the methods that a call may run when all classes of its object have an entry where it is made."""
        classes = self._facts.references.tables.classes_made(func.value, scope) if self._classes_told else set[str]()
        found = {self._symbols.find_method(cls, func.attr.value) for cls in classes if classes <= self._classes_told}
        return found & self._symbols.functions.keys()

    @cached_property
    def _classes_told(self) -> set[str]:
        return {item.target for item in self._analysis.blocked} & self._symbols.classes.keys()

    def _is_local(self, name: str) -> bool:
        """Tell whether a function is defined in another one, and no method: such a one is no attribute of an object."""
        info = self._symbols.functions.get(name)
        return info is not None and info.class_name is None and LOCALS in name

    @cached_property
    def _put_in_objects(self) -> set[str]:
        """
        The names under which code gives an object something: ``x.load = f``, and ``setattr(x, "load", load)``.

        So does ``x.__dict__["load"] = f``.
        """
        found = {target.attr.value for target, _ in self._code.stored if isinstance(target, libcst.Attribute)}
        calls = (one.call for one in self._graph.references if one.call is not None)
        texts = [arg.value for call in calls for arg in call.args if isinstance(arg.value, libcst.SimpleString)]
        texts += [key for target, _ in self._code.stored if (key := _key_of_attribute(target)) is not None]
        return found | {str(text.evaluated_value).rpartition(".")[2] for text in texts}

    @cached_property
    def _kept(self) -> set[str]:
        """
        The functions that an object is made with as an attribute of their name, as in ``SimpleNamespace(load=load)``.

        Where the place that gives them has an entry, that is about the calls from there too.
        """
        tables = self._facts.references.tables
        return {
            one.function
            for one in self._graph.references
            if one.node not in self._told
            if one.function.rpartition(".")[2] in tables.attributes_with(one.node)
        }

    def _is_result(self, node: libcst.BaseExpression, site: Site[libcst.Call], *, is_in_helper: bool = False) -> bool:
        """
        Tell whether an expression is what a session gives for a statement, or a part of that, also through a function.

        The call of the session is awaited, now or once converted, or it has an entry: what comes after it has none.
        """
        value = value_behind(node, site.scope, self._symbols)
        value = value.expression if isinstance(value, libcst.Await) else value
        if isinstance(value, libcst.Call) and isinstance(value.func, libcst.Name) and not is_in_helper:
            helpers = [raw for raw in self._symbols.definitions_behind(value.func, site.scope) if not raw.is_generator]
            given = [
                (one, replace(site, module=raw.scope.module, scope=raw.scope))
                for raw in helpers
                for one in raw.returned
            ]
            return bool(given) and all(self._is_result(one, at, is_in_helper=True) for one, at in given)
        if not isinstance(value, libcst.Call) or not isinstance(value.func, libcst.Attribute):
            return False
        place = CallSite(site.module, *astuple(self._symbols.span_of(site.module, value)))
        is_told = value in self._code.awaited or place in self._explained
        if not is_told or value.func.attr.value not in RUN_STATEMENTS:
            return self._is_result(value.func.value, site, is_in_helper=is_in_helper)
        return not any(thing.kind == "function" for thing in self.reader.read(value.func, site.scope))

    def _is_variable(self, node: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether an expression is the name of a variable, and of no function or import."""
        if not isinstance(node, libcst.Name):
            return False
        _, bindings = self._symbols.possible_bindings(node.value, scope)
        return bool(bindings) and not any(isinstance(binding, Defined | Imported) for binding in bindings)

    def _may_be_function(self, thing: Thing, method: str) -> bool:
        """Tell whether what is called may be a function that is not in sight."""
        if thing.kind == "function":
            return self._is_stub(thing.name)
        return thing.kind in {"unknown", "made", "outside"} and self.reader.may_be_of_project(thing, method)

    def _is_of_store(self, name: str) -> bool:
        """Tell whether a method is one of a class that is a store of auth sessions, or has all its methods."""
        owner = name.rpartition(".")[0]
        if owner in self._analysis.stores or any(self._symbols.is_subclass(owner, store) for store in STORES):
            return True
        return owner in self._symbols.classes and {*self._symbols.defined_names(owner)} >= STORE_METHODS

    def _session_methods(self, called: Called) -> list[str]:
        """Return the method of a session that a call may be, in code that the event loop runs."""
        site, func, method = called.site, called.func, called.method
        if not isinstance(func, libcst.Attribute):
            return []
        if not _is_chain(func.value) and not _plain(_name_called(func.value)).endswith(SESSION_NAMES):
            return []
        if not self.reader.is_call_of_session(called.call, method, site.scope) or not self._may_be_async(called):
            return []
        if self._symbols.resolve(func.value, site.scope) in self._symbols.module_scopes:
            return []
        if self._symbols.origins.value(func.value, site.scope).is_sync:
            return []
        holders = self.reader.read(func.value, site.scope)
        is_open = not holders or any(self.reader.may_be_session(thing, method) for thing in holders)
        return [f"{SESSION}.{method}"] if is_open else []

    def _may_close(self, called: Called, name: str) -> bool:
        """
        Tell whether a call of one of ``CLOSING`` may be one of the coroutine ``name``: other objects have both too.

        Its object has the name of a session, or of the class of the project, or it gets another call of that class in
        the same function. Arguments show a class of the project as well: files and clients take none.
        """
        owner, info = name.rpartition(".")[0], self._symbols.functions.get(name)
        if not isinstance(called.func, libcst.Attribute):
            return info is not None and info.class_name is None
        ends: tuple[str, ...] = (_plain(owner.rpartition(".")[2]),)
        if any(self._symbols.is_subclass(owner, one) for one in (SESSION, names.SESSION, names.ASYNC_SESSION)):
            owner, ends = SESSION, SESSION_NAMES
        elif called.call.args:
            return True
        holder, caller = called.func.value, called.site.caller
        return _plain(_last_name(holder)).endswith(ends) or any(
            isinstance(func := site.node.func, libcst.Attribute)
            and site.caller == caller
            and func.attr.value not in CLOSING
            and self._is_call_of(owner, site, func.attr.value)
            and func.value.deep_equals(holder)
            for site in self._code.calls
        )

    def _is_call_of(self, owner: str, site: Site[libcst.Call], method: str) -> bool:
        """Tell whether a call may be one of a method of a class, or of a session, by its name and arguments."""
        if owner != SESSION:
            info = self._symbols.functions.get(self._symbols.find_method(owner, method) or "")
            return info is not None and signatures.fits(site.node, signatures.of_function(info))
        if (owner, method) not in self._symbols.manifest.session_methods:
            return False
        return signatures.of_session(method) is None or self.reader.is_call_of_session(site.node, method, site.scope)

    def _may_be_async(self, called: Called) -> bool:
        """
        Tell whether a session in some code is an async one, when nothing is known of it.

        It is in a function that is a coroutine, now or after the conversion, in a ``def`` that the event loop runs, and
        in one that is defined in either, unless SQLAlchemy runs that with the sync session, or it is the variant of an
        ``async def`` next to it for sync code. That may have the name of the other one.
        """
        facts, caller, owner = self._facts, called.site.caller, called.site.owner
        if called.outer.node in facts.uses.in_run_sync:
            return False
        if isinstance(owner, FunctionInfo) and not owner.is_async and facts.sync_only.get(caller) == VARIANT:
            return False
        while caller not in facts.outside:
            if caller in self._in_loop:
                return True
            caller, separator, _ = caller.rpartition(f".{LOCALS}.")
            if not separator:
                return False
        return False


def _is_chain(node: libcst.BaseExpression) -> bool:
    """Tell whether an expression is a name, or an attribute or item of one."""
    while isinstance(node, libcst.Attribute | libcst.Subscript):
        node = node.value
    return isinstance(node, libcst.Name)


def _key_of_attribute(node: libcst.BaseExpression) -> libcst.SimpleString | None:
    """Return the text with the name of the attribute that ``x.__dict__["load"]`` or ``vars(x)["load"]`` is."""
    match node:
        case libcst.Subscript(
            value=libcst.Attribute(attr=libcst.Name(value="__dict__")) | libcst.Call(func=libcst.Name(value="vars")),
            slice=[libcst.SubscriptElement(slice=libcst.Index(value=libcst.SimpleString() as key))],
        ):
            return key
    return None


def _plain(name: str) -> str:
    """Return a name without its underscores and capitals, which a class and a variable write differently."""
    return name.replace("_", "").lower()


def _last_name(node: libcst.BaseExpression) -> str:
    """Return the last part of the name of an object, or the text that it is an item for."""
    match node:
        case libcst.Name(value=name) | libcst.Attribute(attr=libcst.Name(value=name)):
            return name
        case libcst.Subscript(slice=[libcst.SubscriptElement(slice=libcst.Index(value=libcst.SimpleString() as key))]):
            return str(key.evaluated_value)
    return ""


def _name_called(node: libcst.BaseExpression) -> str:
    """Return the last name of an object, or of the function whose call gives it."""
    return _last_name(node.func if isinstance(node, libcst.Call) else node)


def _is_like_store(call: libcst.Call, func: libcst.Name | libcst.Attribute) -> bool:
    """Tell whether a call names an argument of a store, or is made on what has the name of one."""
    if any(arg.keyword is not None for arg in call.args):
        return True
    holder = func.value if isinstance(func, libcst.Attribute) else func
    while isinstance(holder, libcst.Call):
        holder = holder.func
    last = holder.attr if isinstance(holder, libcst.Attribute) else holder
    return isinstance(last, libcst.Name) and last.value.lower().endswith(STORE_NAMES)
