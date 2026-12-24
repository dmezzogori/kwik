"""
What decides which functions are converted, and the two nested fixpoints that do.

``analysis`` states the rules, why they end and why their result does not depend on an order.
"""

from __future__ import annotations

from dataclasses import astuple, dataclass, field, replace
from functools import cached_property, partial
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal

import libcst

from kwik_migrate.convert import findings, names
from kwik_migrate.convert.arguments import call_in_started_thread, run_elsewhere
from kwik_migrate.convert.by_name import ReadByName
from kwik_migrate.convert.contexts import (
    CALLED,
    FINALIZER,
    VARIANT,
    WITH_SYNC_SESSION,
    WRAPPER,
    consumer_of,
    find_excluded,
    find_listening,
    find_sync_only,
    is_run_in_thread,
)
from kwik_migrate.convert.coroutines import Conversions
from kwik_migrate.convert.families import Families, find_forced, find_stores, given_to_kwik, store_sessions
from kwik_migrate.convert.loops import KEPT_RUNNER
from kwik_migrate.convert.object_factories import ObjectFactories
from kwik_migrate.convert.references import References
from kwik_migrate.convert.registries import Registries
from kwik_migrate.convert.roots import (
    ALREADY_ASYNC,
    BACKGROUND_TASK,
    DROP_RESULTS,
    EXTERNAL_OVERRIDE,
    ROUTE,
)
from kwik_migrate.convert.runners import find_runner
from kwik_migrate.convert.scopes import LOCALS, parameters_of
from kwik_migrate.convert.session_dependencies import find_session_dependencies
from kwik_migrate.convert.shared_engines import SharedEngines, names_in
from kwik_migrate.convert.symbols import FunctionInfo
from kwik_migrate.convert.sync_objects import value_behind
from kwik_migrate.convert.tasks import Surroundings, classify_tasks, find_tasks
from kwik_migrate.convert.untyped import SyncReader, UntypedReader, given_to_wrapper
from kwik_migrate.convert.uses import AWAITED_LATER, CallSite, find_uses, given_to, with_first
from kwik_migrate.convert.values import Handed, State

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence

    from kwik_migrate.convert.callables import Thing
    from kwik_migrate.convert.calls import CallEdge, CallGraph, ValueReference
    from kwik_migrate.convert.config import Config
    from kwik_migrate.convert.given_to_sync import Arrival
    from kwik_migrate.convert.held import Fate
    from kwik_migrate.convert.manifest import Manifest
    from kwik_migrate.convert.registries import Place
    from kwik_migrate.convert.roots import Roots
    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.convert.symbols import SymbolIndex
    from kwik_migrate.convert.task_shapes import Problem
    from kwik_migrate.convert.untyped import UntypedUse
    from kwik_migrate.convert.uses import Factory, Part, Use
    from kwik_migrate.convert.values import Value

StayKind = Literal["external", "context", "sync", "task", "excluded"]
STAY_KINDS: tuple[StayKind, ...] = ("external", "sync", "context", "task", "excluded")
"""Why a function stays sync; for a family, the first of them counts."""


@dataclass(frozen=True)
class Stay:
    """
    What keeps a function sync.

    ``external``: a library calls it. ``context``: it is a function that cannot await, and ``detail`` says which.
    ``sync``: it is a sync root or on the side of ``detail``, a sync root or a function that has a sync session.
    ``task``: a worker of Celery calls it. ``excluded``: it works on a sync connection.
    """

    kind: StayKind
    function: str
    detail: str = ""


@dataclass(frozen=True)
class Shared:
    """A place on the sync side that reads ``name``, which ``factories`` of a module or class make."""

    site: CallSite
    name: str
    factories: frozenset[CallSite]


@dataclass(frozen=True)
class FixtureCalls:
    """
    What the graph of the fixtures adds to what the source shows by itself; the default is nothing.

    So do the functions of the application that a ``Depends(...)`` was given, and that its code calls (``markers``).

    A call stands for itself, as the node of the index, and a function by its qualified name.
    """

    calls: Mapping[libcst.Call, str] = field(default_factory=dict)
    """
    The calls whose callee is the value of a fixture, with what they lead to.

    That is the function of the project that the fixture returns, as in ``tests.conftest.make_book.<locals>._make``, or
    a coroutine of kwik, for which the name of a fixture stands when its value is an async callable. In the application
    it is the function of a marker, as ``app.guards.limit.<locals>.check`` for ``limit(1).dependency(request)``.
    """
    unproven: Mapping[libcst.Call, tuple[str, ...]] = field(default_factory=dict)
    """Those that may lead to one of these functions or coroutines, or to something else."""
    alike: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    """For a function of the tests, others that the same call may lead to: they are converted together."""
    given: frozenset[tuple[str, str]] = frozenset()
    """Each function of a fixture with a function that it gives: whoever calls that one is in the tables above."""
    passed_on: tuple[ValueReference, ...] = ()
    """The places that give such a function to something that is not followed, or keep it there."""
    called_there: Mapping[libcst.CSTNode, tuple[libcst.Call, ...]] = field(default_factory=dict)
    """For what is given to a mock as one of its attributes, the calls of that: nothing is left when all await."""
    unnamed: Mapping[libcst.Call, tuple[str, ...]] = field(default_factory=dict)
    """
    The calls of ``getfixturevalue`` whose name is not literal, with the functions that the fixture may give. One whose
    function code in sight calls is not among them: it is read as if the name were literal.
    """
    for_client: frozenset[libcst.CSTNode] = frozenset()
    """The functions that kwik's client gets: it awaits its hooks, and an entry says that it has no portal in 2.0."""
    replacing: frozenset[str] = frozenset()
    """The functions of fixtures in the place of one of kwik that gives something async, which kwik's own then use."""
    overriding: frozenset[str] = frozenset()
    """The functions of all fixtures in the place of one of kwik: the report of the graph has an entry for each."""
    coroutines: frozenset[str] = frozenset()
    """The functions of the tests that take the place of an async callable of kwik, for some callers or for all."""
    corrected: frozenset[str] = frozenset()
    """Others that do, and that are ``async def`` already."""
    named: frozenset[libcst.Call] = frozenset()
    """Those in ``unnamed`` whose names are in sight, as in a mark: ``getfixturevalue`` can set these fixtures up."""
    tables: frozenset[libcst.Call] = frozenset()
    """The calls in tests that create or drop tables, each a statement, which ``run_sync`` can run."""
    left: Mapping[str, Arrival] = field(default_factory=dict)
    """
    The tests that are left as they are, because they give an async session to code that stays sync: each with what
    arrives there. The analysis finds them; what is in them is then missing from the tables above. Their entries say
    what to do by hand.
    """

    def is_async_fixture(self, expression: libcst.BaseExpression, scope: Scope) -> bool:  # noqa: ARG002
        """Tell whether an expression is the session or engine that an async fixture of kwik gives, for certain."""
        return False

    def leading_to_session(self, function: str) -> Sequence[str]:  # noqa: ARG002
        """Return the fixtures through which a test or fixture may get an async session or engine, by their names."""
        return ()

    def shares_session(self, function: str) -> bool:  # noqa: ARG002
        """Tell whether something else than one test, or one fixture of it, may use the session of kwik in the test."""
        return False

    def is_request(self, expression: libcst.BaseExpression, scope: Scope) -> bool:  # noqa: ARG002
        """Tell whether an expression in a test is a method of kwik's client that sends a request, for some callers."""
        return False

    def things(self, expression: libcst.BaseExpression, scope: Scope) -> list[Thing]:  # noqa: ARG002
        """Return everything an expression in a test may stand for, also what a fixture gives."""
        return []

    def fix_of_unproven(self, call: libcst.CSTNode, module: str, tests: Collection[str]) -> str | None:
        """Return what to do about one of the ``unproven`` calls when it gives a coroutine, None for any other call."""
        if call not in self.unproven:
            return None
        return findings.AWAIT_OF_FIXTURE if module in tests else findings.AWAIT_OF_FACTORY

    def without_left(self, graph: CallGraph) -> FixtureCalls:
        """Return the same without what is in the code of the tests that are left, and of the functions in them."""

        def is_left(name: str) -> bool:
            return any(outer in self.left for outer in _around(name))

        nodes = {site.node for site in graph.code.calls if is_left(site.caller)}
        return replace(
            self,
            calls={node: callee for node, callee in self.calls.items() if node not in nodes},
            unproven={node: callees for node, callees in self.unproven.items() if node not in nodes},
            passed_on=tuple(reference for reference in self.passed_on if not is_left(reference.holder)),
            unnamed={node: given for node, given in self.unnamed.items() if node not in nodes},
            tables=self.tables - nodes,
        )


class Facts:
    """What is known of a project before it is decided what is converted."""

    def __init__(  # noqa: PLR0913, PLR0915
        self,
        symbols: SymbolIndex,
        roots: Roots,
        config: Config,
        manifest: Manifest,
        fixtures: FixtureCalls,
        *,
        left_tasks: Mapping[str, Problem] = MappingProxyType({}),
        without_loop: frozenset[str] = frozenset(),
    ) -> None:
        """
        Read the project; ``fixtures`` has the targets of calls that their own code does not prove.

        ``left_tasks`` has tasks of Celery that are not split although they could be, each with the reason.
        ``without_loop`` has functions that start an event loop today, and await in its place once the project is
        converted.
        """
        self.left, self.left_tasks = fixtures.left, left_tasks
        fixtures = fixtures.without_left(roots.graph) if fixtures.left else fixtures
        graph = roots.graph.with_calls(fixtures.calls, fixtures.unproven, fixtures.alike, symbols)
        self.symbols, self.roots, self.config, self.manifest, self.graph = symbols, roots, config, manifest, graph
        self.without_loop = without_loop
        self.fixtures = fixtures
        self.with_tables: frozenset[str] = frozenset()
        """The functions of the tests to convert because they create or drop tables on an async engine."""
        self.asynchronous = frozenset(
            name
            for name, info in symbols.functions.items()
            if all(getattr(one, "is_async", True) for one in symbols.redefinitions.get(name, (info,)))
        )
        self.test_modules = symbols.test_modules
        self.families = Families.build(graph)
        self.session_dependencies = find_session_dependencies(symbols, graph, self.families, roots, fixtures.passed_on)
        """Those and the routes that kwik gives the session: it wants coroutine functions there, whatever they do."""
        self.stores = find_stores(symbols, config, graph)
        self.forced, self.missing, self.unfit = find_forced(
            symbols, manifest, self.families, given_to_kwik(symbols, manifest, self.stores, roots), self.test_modules
        )
        self.forced |= fixtures.coroutines
        self.listening = find_listening(symbols, graph, self.is_for_tests)
        """The functions that one of the project gives to ``event.listen``, each with the calls of it."""
        self.sync_only = {
            name: reason
            for name, reason in find_sync_only(symbols, roots, self.is_for_tests, self.listening).items()
            if name not in self.forced
        }
        self.excluded = find_excluded(symbols) - self.forced
        self.uses = find_uses(symbols, graph, store_sessions(symbols, self.stores), fixtures.calls, self.excluded)
        self._answers: dict[tuple[object, ...], bool] = {}
        self.kept = {name: reason for name, reason in roots.sync_roots.items() if name not in self.forced}
        """The sync roots."""
        self.keeping_own = self._find_keeping_own()
        """Those in the tests that keep only code of their own sync: other tests may use what they call."""
        self.wrapped = {
            name: found
            for name, others in graph.wrappers.items()
            if (found := tuple(other for other in others if self.sync_only.get(other) in {WRAPPER, VARIANT}))
        }
        """For each function under decorators of the project, the plain wrappers in its place, which stay sync."""
        self.around = callers_in(self.wrapped)
        """For each of those wrappers, the functions it is around."""
        self._sort_tasks()

        whole = self.tasks.keys() - self.split_tasks
        self.in_task = {
            name: task for name in (*symbols.functions, *symbols.classes) for task in _around(name) if task in whole
        }
        """The functions and classes in the source of a task that is not split, and the task itself, with the task."""
        self.apart = self.in_task.keys() | self.excluded
        """The functions that never get an async session, whoever calls them."""
        self.outside = self.apart | self.kept.keys() | self.with_sync_session
        """Those, and the sync roots: none of them counts as run in the event loop."""
        self.called = self.calls_that(
            lambda edge: (
                self.uses.run_by.get(edge.node) != names.BRIDGE_WAIT
                and (edge.caller not in self.with_sync_session or self.passes_parameter(edge))
            )
        )
        """
        What each function calls, in whatever way; what SQLAlchemy calls only counts with the session it is given.

        What it gives to ``wait`` of the bridge is left out: that runs in the event loop, whatever keeps this one sync.
        """
        self.pinned, self.failing, self.shares = self._sync_side()
        starts = roots.async_roots.keys() | self.split_tasks | self._given_to_tests()
        self.loop_starts = sorted(starts - self.apart - self.kept.keys() - self._only_with_sync())
        self.idle = {
            name: found
            for name in self.wrapped
            if name in self.asynchronous
            or all(own_stay(self, member, self.pinned) is None for member in self.families.of(name))
            if (found := frozenset(self.uses.decorators.of(symbols.functions[name]).idle))
        }
        """For each function that is or may become ``async def``, the variants of its wrappers that do not run then."""
        self._sort_uses()
        self.needed_by_wrappers = frozenset(
            name for name in self.wrapped if (name in self.idle and self._idle_awaits(name)) or self._given_awaits(name)
        )
        """
        The functions to convert because of a wrapper: of a sync variant that would await, for the async one to run, or
        of one that awaits what it gives to the function.
        """
        self.on_both_sides: frozenset[str] = frozenset()
        """The pinned functions that async code leads to as well, among those whose closures use what they are given."""
        self.leads_to = self._find_leads()
        """What each function calls that runs in the event loop, or in a thread it waits for, when it does."""
        self.leads_directly_to = self.calls_that(lambda _: True, with_threads=False, with_idle=False)
        """What each function calls in its own thread, whatever it passes."""

        self.dependents: dict[CallSite, list[CallSite]] = {}
        for site, factory in self.uses.factories.items():
            for need in factory.needs:
                self.dependents.setdefault(need, []).append(site)
        self.makers = {site for site, factory in self.uses.factories.items() if self._only_makes(factory)}
        self.following: set[CallSite] = set()
        """
        The calls of a session factory that async code needs, in code that stays sync: they give an async session too.

        It fills while the analysis finds what async code needs.
        """

    def again(
        self, fixtures: FixtureCalls, *, left_tasks: Mapping[str, Problem], without_loop: frozenset[str]
    ) -> Facts:
        """
        Return the facts with more tasks of Celery that are not split, or functions that start no event loop.

        ``fixtures`` is what the analysis began with: without these tasks, a test may be right that was left because of
        what they make async.
        """
        changes = {"left_tasks": {**self.left_tasks, **left_tasks}, "without_loop": self.without_loop | without_loop}
        return Facts(self.symbols, self.roots, self.config, self.manifest, fixtures, **changes)

    def _sort_tasks(self) -> None:
        """Find the tasks of Celery, and which of them are split."""
        symbols, graph, setting = self.symbols, self.graph, self.config.runner
        tasks = {
            name: info
            for name, info in find_tasks(symbols, graph).items()
            if name not in self.forced and name not in self.kept
        }
        self.found_tasks = tasks.keys()
        self.runner = find_runner(setting, symbols) if tasks else None
        """The runner of the tasks."""
        self.reaching = self._reaching()
        shared_by = SharedEngines(symbols).used_by
        known = (self.references, self.reaching, self.kept, setting, self.runner, shared_by)
        around = Surroundings(symbols, graph, *known, self.left_tasks, self.without_loop, self.fixtures.calls.keys())
        self.tasks = classify_tasks(tasks, around)
        self.split_tasks = frozenset(name for name, task in self.tasks.items() if task.state == "split")

    def _find_keeping_own(self) -> frozenset[str]:
        """Add the tests that are left to the sync roots; return them with those that a library calls."""
        external = {name for name, reason in self.kept.items() if reason == EXTERNAL_OVERRIDE}
        left = {name: outer for name in self.symbols.functions if (outer := self.left_with(name)) in self.left}
        self.in_left_test = left
        """The tests that are left, and the functions in them, each with the test."""
        self.kept |= {name: outer for name, outer in left.items() if name not in self.forced | self.asynchronous}
        return frozenset(filter(self.is_test_code, external)) | left.keys()

    def is_in_reported_task(self, name: str) -> bool:
        """Tell whether a function is a task of Celery that has a finding, or in one: it speaks for all of the task."""
        task = self.tasks.get(self.in_task.get(name, ""))
        return task is not None and task.state != "untouched"

    def left_with(self, name: str) -> str:
        """Return the test that a function is left with, or the function itself."""
        return next((outer for outer in _around(name) if outer in self.left), name)

    def _given_to_tests(self) -> set[str]:
        """Return the functions of the tests that fixtures give: only a test can call them, in sight or not."""
        return {function for _, function in self.fixtures.given if self.is_test_code(function)}

    def _sort_uses(self) -> None:
        """Fill the tables that say what each function awaits."""
        self.by_holder: dict[str, list[Use]] = {}
        self.callers: dict[str, list[str]] = {}
        self.await_kwik: list[str] = []
        """The functions, and other code, that call a coroutine of kwik directly in their body."""
        self.starts_loop: set[str] = set()
        """The functions that call ``asyncio.run``, or another one of ``loops``, directly in their body."""
        self.session_uses: dict[str, list[Use]] = {}
        """What each function awaits or enters on sessions directly in its body."""
        self.with_sessions: dict[str, list[Use]] = {}
        """The same with what is not proven to be async, or is so for some sources of the session only."""
        for use in self.uses.uses:
            self.by_holder.setdefault(use.holder, []).append(use)
            is_run = self.handling(use) == "run"
            # The coroutine that replaces that of a thread asks for nothing else in the code around it.
            if use.place != "body" or use.is_done or use.is_offload or use.is_called or is_run:
                continue
            if use.is_of_session:
                self.with_sessions.setdefault(use.holder, []).append(use)
            if use.is_untold or use.is_mixed:
                continue
            if use.is_of_session:
                self.session_uses.setdefault(use.holder, []).append(use)
            elif use.kind == "project":
                is_left = self.is_sync_test_call(use) or self.gives_sync_to_forced(use)
                if not is_left and not self.symbols.functions[use.target].is_generator:
                    self.callers.setdefault(use.target, []).append(use.holder)
            elif use.kind == "kwik":
                self.await_kwik.append(use.holder)
            elif use.kind == "loop" and use.target != KEPT_RUNNER:
                self.starts_loop.add(use.holder)
        self.await_kwik += self._left_in_tasks()

    def _left_in_tasks(self) -> Iterator[str]:
        """
        Yield the functions in a task that is split now that call what an earlier run made a coroutine.

        That run left the task with all that is in it; otherwise it would have converted them with what they call.
        """
        for target in sorted(self.asynchronous & self.callers.keys()):
            yield from filter(self.is_in_split_task, self.callers[target])

    @cached_property
    def calls_at(self) -> dict[libcst.CSTNode, Site[libcst.Call]]:
        """The calls of the project, by their node."""
        return {site.node: site for site in self.graph.code.calls}

    @cached_property
    def conversions(self) -> Conversions:
        """What tells the functions that a conversion before this one has made ``async def``."""
        return Conversions(self)

    @cached_property
    def already(self) -> frozenset[str]:
        """
        The functions that a conversion before this one has made ``async def``, as far as their code shows it.

        What gets one of them may not know it yet. The others were coroutines before: code that works awaits them.
        """
        return self.conversions.with_corrected(())

    @cached_property
    def with_sync_session(self) -> frozenset[str]:
        """
        The functions that SQLAlchemy calls with the sync session inside an async one.

        One that it gets from a table, as in ``run_sync(CHECKS["count"])``, is not known to be one. It becomes a
        coroutine when a route calls it too, and has the entry of a function in a table: ``run_sync`` needs a sync one.
        """
        return frozenset(name for name, reason in self.sync_only.items() if reason in WITH_SYNC_SESSION)

    @cached_property
    def method_values(self) -> tuple[tuple[Use, ValueReference], ...]:
        """
        The coroutines of kwik and of sessions that are named and not called, each with the place that does so.

        Those in tests that have rules of their own are left out: the methods of a client, what a mock is made of, what
        a fixture gives, and what pytest calls at the end of a test.
        """
        return tuple(one for one in self.uses.values if not self._is_of_tests(one[1]))

    def _is_of_tests(self, reference: ValueReference) -> bool:
        info, receiver = self.symbols.functions.get(reference.holder), reference.receiver
        scope = self.symbols.scope_named(reference.holder, reference.module, reference.span)
        name = None if receiver is None else self.symbols.resolve(receiver.func, scope)
        is_given = info is not None and info.pytest_role == "fixture" and name in {None, names.PARTIAL}
        is_client = reference.function.startswith("kwik.testing.")
        is_of_mock = (name or "").rpartition(".")[0] in names.MOCK_MODULES
        return is_client or is_given or is_of_mock or consumer_of(reference, self.symbols) == FINALIZER

    @cached_property
    def references(self) -> References:
        """What reads the uses of functions that are named and not called."""
        others = [reference for _, reference in self.uses.values]
        return References(self.symbols, self.graph, others, self.uses.unsure)

    @cached_property
    def registries(self) -> Registries:
        """What finds where the decorators of the project keep a function, or give it to other code."""
        return Registries(self.symbols, self.uses.decorators, self.references.runs)

    def calls_from_registry(self, function: str) -> Iterator[Site[libcst.Call]]:
        """Yield the calls of a function from where a decorator keeps it."""
        yield from self._calls_from(self.registries.places_of(function))

    def _calls_from(self, places: Iterable[Place]) -> Iterator[Site[libcst.Call]]:
        tables = self.references.tables
        for place in places:
            yield from (site for node in tables.put_in(place.node) for site in tables.calls_of(node))

    def _getting(self, places: Iterable[Place]) -> Iterator[libcst.Call]:
        """Yield the calls that get a function from some places where code keeps it, as those of a thread do."""
        tables = self.references.tables
        for place in places:
            yield from (call for node in tables.put_in(place.node) for call, _ in tables.given_to(node))

    def kept_where_given(self, reference: ValueReference) -> list[Place]:
        """Return where the functions that get one keep it or give it to other code, as ``bus.on(name, load)`` does."""
        return [place for one in self.references.receiving(reference) for place in self.registries.find(*one)]

    def calls_from(self, reference: ValueReference) -> list[Site[libcst.Call]]:
        """Return the calls in sight of a function from where it is given or kept, also from where its receiver does."""
        sites = [self.calls_at[node] for node in self.references.calls_from(reference) if node in self.calls_at]
        sites += self._calls_from(self.kept_where_given(reference))
        return [*{site.node: site for site in sites}.values()]

    @cached_property
    def called_elsewhere(self) -> dict[libcst.CSTNode, dict[str, libcst.Call]]:
        """
        The functions that calls find in a table, an object or a parameter, or by a name that is made when they run.

        So are the methods of an object in a table. Each comes with the call as the function gets it: with the object of
        a method, and what ``partial`` has, before the other arguments. A call that has a thread run one counts as well,
        with the call that the thread makes.
        """
        found: dict[libcst.CSTNode, dict[str, libcst.Call]] = {}
        for reference in self.graph.references:
            run = {site.node: site.node for site in self.calls_from(reference)}
            threads = self._run_in_threads(self.references.given_from(reference))
            # An edge shows what a thread gets by its name.
            run |= {node: call for node, call in threads.items() if call.func is not reference.node}
            run |= self._run_in_threads(self._getting(self.kept_where_given(reference)))
            for node, call in run.items():
                before = [libcst.Ellipsis()] * self._filled_before(reference)
                found.setdefault(node, {})[reference.function] = with_first(call, *before)
        for name in sorted({info.name for _, info in self.graph.code.decorators}):
            run = {site.node: site.node for site in self.calls_from_registry(name)}
            run |= self._run_in_threads(self._getting(self.registries.places_of(name)))
            for node, call in run.items():
                found.setdefault(node, {})[name] = with_first(call)
        for name in self.symbols.functions:
            for site, read in self.read_by_name.calls_of(name).items():
                before = [read.site.node.args[0].value] if read.is_bound else []
                found.setdefault(site.node, {})[name] = with_first(site.node, *before)
        known = {edge.node for edge in self.graph.edges}
        for site in self.graph.code.calls:
            if isinstance(func := site.node.func, libcst.Attribute) and site.node not in known:
                classes = self.references.tables.classes_given(func.value, site.scope)
                methods = {self.symbols.find_method(cls, func.attr.value) for cls in classes}
                if own := sorted(methods & self.symbols.functions.keys()):
                    found.setdefault(site.node, {}).update(dict.fromkeys(own, with_first(site.node, func.value)))
        return found

    def _run_in_threads(self, calls: Iterable[libcst.Call]) -> dict[libcst.Call, libcst.Call]:
        """Return those of some calls with a function that have a thread run it, each with what the thread calls."""
        threads, receivers = self.threads, self.graph.code.receivers
        found = calls if threads else ()
        around = (one for call in found for one in (call, receivers.get(call)))  # it may be in ``partial``
        return {call: threads[call] for call in around if call in threads}

    @cached_property
    def threads(self) -> dict[libcst.Call | None, libcst.Call]:
        """The calls that have a thread or an executor run something, each with what is called there."""
        found: dict[libcst.Call | None, libcst.Call] = {}
        for site in self.graph.code.calls:
            resolve = partial(self.symbols.resolve, scope=site.scope)
            call = run_elsewhere(site.node, resolve) or call_in_started_thread(site.node, resolve)
            if call is not None:
                found[site.node] = call
        return found

    def is_run_of_thread(self, function: str) -> bool:
        """Tell whether a function is ``run`` of a subclass of ``threading.Thread``, which ``start`` calls."""
        info = self.symbols.functions.get(function)
        is_run = info is not None and info.class_name is not None and info.node.name.value == "run"
        return is_run and self.symbols.is_subclass(info.class_name, names.THREAD_CLASS)

    def _filled_before(self, reference: ValueReference) -> int:
        """Return how many parameters of a function are filled, by their place, before it is called."""
        symbols, node, call = self.symbols, reference.node, reference.call
        scope = symbols.scope_named(reference.holder, reference.module, reference.span)
        is_bound = isinstance(node, libcst.Attribute) and not symbols.reads_class(node.value, scope)
        filled = int(is_bound and symbols.functions[reference.function].class_name is not None)
        while call is not None and symbols.resolve(call.func, scope) == names.PARTIAL:
            filled += sum(arg.keyword is None for arg in call.args) - 1
            call = self.graph.code.receivers.get(call)
        return filled

    @cached_property
    def read_by_name(self) -> ReadByName:
        """What finds the methods that code reads by a name which is made when it runs."""
        return ReadByName(self.symbols, self.graph.code, self.graph.code.awaited | self.uses.run_by.keys())

    @cached_property
    def open(self) -> frozenset[str]:
        """The functions that other code calls as well, or may call: roots, those that are values or are decorated."""
        roots, uses = self.roots, self.uses
        found = {name for name, reasons in roots.async_reasons.items() if set(reasons) != {ALREADY_ASYNC}}
        found |= roots.sync_roots.keys() | {reference.function for reference in self.graph.references}
        found |= {info.name for info in self.symbols.function_of.values() if uses.decorators.of(info).unknown}
        decorated = {info.name for _, info in self.graph.code.decorators}
        return frozenset(found | {name for name in decorated if self.registries.places_of(name)})

    @cached_property
    def of_left_tasks(self) -> frozenset[str]:
        """
        The functions that only tasks which are left as they are lead to, also from a table or by giving them to a call.

        The entry of the task says what to do about them too.
        """
        left = {name for name, task in self.in_task.items() if self.tasks[task].state == "reported"}
        if not left:
            return frozenset()
        runs = {name: [*callees] for name, callees in self.called.items()}
        for reference in self.graph.references:
            holders = {reference.holder}
            if self.references.kept(reference, lambda _: True).handling == "awaited":
                holders = {site.caller for site in self.references.tables.calls_of(reference.node)} or holders
            for holder in holders:
                runs.setdefault(holder, []).append(reference.function)
        for name in {info.name for _, info in self.graph.code.decorators}:
            for site in self.calls_from_registry(name):
                runs.setdefault(site.caller, []).append(name)
        found = nearest({name: name for name in left}, runs).keys()
        registered = {name for name, reasons in self.roots.async_reasons.items() if set(reasons) != {ALREADY_ASYNC}}
        starts = (runs.keys() - found) | registered | self.forced | self.kept.keys()
        return frozenset(found - nearest({name: name for name in starts}, runs, without=left).keys())

    @cached_property
    def given_both(self) -> dict[str, tuple[str, tuple[Part, ...]]]:
        """
        The functions that one call gives a sync session and an async one, with its function and what it passes.

        In a task that is not split, both are sync.
        """
        found: dict[str, tuple[str, tuple[Part, ...]]] = {}
        for edge in self.edges:
            if self.gives_both(edge) and edge.caller not in self.in_task:
                found.setdefault(edge.callee, (edge.caller, self.uses.both[edge.node]))
        return found

    def gives_both(self, edge: CallEdge) -> bool:
        """
        Tell whether a call gives its function a sync session and an async one, and that may use both.

        One that the call passes itself counts always. One that an object has does when the function, or something that
        it calls, takes a session out of an object, or gives an object with one to a coroutine of kwik.
        """
        parts = self.uses.both.get(edge.node, ())
        wanted = frozenset(part.attribute for part in parts if part.kind != "sync")
        others = frozenset(part.attribute for part in parts if part.kind == "sync") - wanted
        return "" in wanted or (bool(wanted) and self._takes_session(edge.callee, wanted, others))

    def _takes_session(self, function: str, wanted: frozenset[str], others: frozenset[str]) -> bool:
        """
        Tell whether a function, or one that it calls, reads an attribute with an async session.

        That is one of those ``wanted``, or another one that is a session, but for ``others``, which are sync there.
        """
        key = (function, wanted, others)
        if key not in self._answers:
            reached = nearest({function: function}, self._called_with_closures)
            reads = [site for name in reached for site in self._reads.get(name, ())]
            self._answers[key] = any(
                site.node.attr.value in wanted or (site.node.attr.value not in others and self._is_session(site))
                for site in reads
            ) or any(self._gives_context(name) for name in reached)
        return self._answers[key]

    def _is_session(self, read: Site[libcst.Attribute]) -> bool:
        """Tell whether an attribute is a session or the like that may be async, and not of another session."""
        origins = self.symbols.origins
        value, holder = origins.value(read.node, read.scope), origins.value(read.node.value, read.scope)
        return value.state in {State.ASYNC, State.DOUBT} and value.kind is not None and holder.kind is None

    def _gives_context(self, function: str) -> bool:
        """Tell whether a function gives a coroutine of kwik an object that has a session."""
        origins, type_of = self.symbols.origins, self.symbols.type_of
        return any(
            path
            for use in self._awaiting_kwik.get(function, ())
            for node in given_to(use.code.node)  # type: ignore[arg-type]
            for path, _ in origins.sessions_in(origins.value(node, use.code.scope), type_of(node, use.code.scope))
        )

    @cached_property
    def _reads(self) -> dict[str, list[Site[libcst.Attribute]]]:
        """The attributes that are read in each function, without those that are called."""
        found: dict[str, list[Site[libcst.Attribute]]] = {}
        for site in self.graph.code.reads:
            found.setdefault(site.caller, []).append(site)
        return found

    @cached_property
    def _awaiting_kwik(self) -> dict[str, list[Use]]:
        """The calls of coroutines of kwik in each function."""
        found: dict[str, list[Use]] = {}
        for use in self.uses.uses:
            if use.kind == "kwik":
                found.setdefault(use.holder, []).append(use)
        return found

    @cached_property
    def _called_with_closures(self) -> dict[str, tuple[str, ...]]:
        """What each function calls, with the functions that are defined in it."""
        found = dict(self.called)
        for name in self.symbols.functions:
            outer = name.rpartition(f".{LOCALS}.")[0]
            if outer:
                found[outer] = (*found.get(outer, ()), name)
        return found

    @property
    def edges(self) -> tuple[CallEdge, ...]:
        """The calls in the source, and those that something else makes of the functions it is given."""
        return (*self.graph.edges, *(call.edge for call in self.uses.handed))

    def is_for_tests(self, module: str, function: str) -> bool:
        """Tell whether code of ``module`` says nothing of ``function``: the one is of the tests, the other is not."""
        return module in self.test_modules and self._module_of(function) not in self.test_modules

    def is_last(self, function: str) -> bool:
        """Tell whether the framework calls a function, and no code gets what it gives back."""
        return not DROP_RESULTS.isdisjoint(self.roots.async_reasons.get(function, ()))

    def is_test_code(self, function: str) -> bool:
        """Tell whether a function is in the path of the tests."""
        return self._module_of(function) in self.test_modules

    def uses_given_session(self, name: str) -> bool:
        """Tell whether a function awaits something on a session it does not make: a parameter, or an attribute."""
        factories = self.uses.factories
        own = (
            {site for site in use.needs if site not in factories or not self._is_given(factories[site], name)}
            for use in self.with_sessions.get(name, ())
        )
        return not all(own)

    def leads_to_given_session(self, name: str) -> bool:
        """Tell the same of a function and of what it calls."""
        return any(map(self.uses_given_session, nearest({name: name}, self.leads_to, without=self.asynchronous)))

    def _is_given(self, factory: Factory, name: str) -> bool:
        """Tell whether a session is given to a function, or the factory that it calls for it is."""
        if factory.name in names.SESSION_SCOPES:
            return True
        node = factory.code.node
        if factory.name != names.SESSIONMAKER or not isinstance(node, libcst.Call):
            return False
        return Handed(name) in self.symbols.origins.value(node.func, factory.code.scope).conditions

    def is_sync_test_call(self, use: Use) -> bool:
        """Tell whether a test gives a sync session to a function of the application."""
        return self.passes_sync(use.code.node) and self.is_for_tests(use.code.module, use.target)

    def gives_sync_to_forced(self, use: Use) -> bool:
        """Tell whether code gives a sync session to a function that is converted all the same, since kwik awaits it."""
        return use.kind == "project" and use.target in self.forced and self.passes_sync(use.code.node)

    def gives_coroutine(self, use: Use, converted: Collection[str]) -> bool:
        """
        Tell whether a call of a function of the project gives a coroutine once the functions in ``converted`` do.

        One that is ``async def`` already gives one as well, which matters in the code that this run converts: a
        ``converted`` function, or a task of Celery that is split. An earlier run may have converted what they call.
        Code that is ``async def`` already is taken as it is, and so are the other tasks, ``in_task``.
        """
        is_code_converted = use.holder in converted or self.is_in_split_task(use.holder)
        return use.target in converted or (is_code_converted and use.target in self.asynchronous)

    def is_in_split_task(self, name: str) -> bool:
        """Tell whether a function is a task that is split, or in one: both are a part of the code that is converted."""
        return name.partition(f".{LOCALS}.")[0] in self.split_tasks

    @cached_property
    def awaitable(self) -> dict[libcst.CSTNode, Use]:
        """The calls that get an ``await`` when what they call is a coroutine, by their node."""
        return {use.code.node: use for use in self.uses.uses if use.form == "await" and not use.is_mixed}

    def gave_coroutine(self, function: str) -> bool:
        """Tell whether a call of a function gave a coroutine before this run: its own, or that of a wrapper."""
        wrappers = self.uses.decorators.of(self.symbols.functions[function]).wrappers
        return function in self.asynchronous or any(
            one.wrapper is not None and one.wrapper.node.asynchronous is not None for one in wrappers
        )

    def handling(self, use: Use, converted: Collection[str] | None = None) -> Literal["await", "run", "unknown"]:
        """
        Tell what is to be done where a call gives a coroutine.

        ``run``: something in sight awaits or runs it. ``unknown``: it gave one before this run too, and nothing in
        sight shows whether what gets it needs the result. What kwik or a session gave was a result, so it is not known
        either when only the name of a method says that it runs a coroutine. ``converted`` has the functions that this
        run converts, None stands for all.
        """
        is_new = use.kind == "project" and not self.gave_coroutine(use.target)
        if use.runner is not None:
            if use.kind != "project" and use.runner not in {AWAITED_LATER, *names.COROUTINE_CONSUMERS}:
                return "unknown"
            return "run" if not is_new or self.gives_the_same(use.target, converted) else "await"
        if use.form != "await" or use.place != "body" or not isinstance(use.code.owner, FunctionInfo):
            return "await"
        is_result = use.kind != "project"  # then only what is certain counts
        is_other = is_result and (use.kind not in {"kwik", "session"} or use.code.node in self.uses.managers)
        if is_other or (is_new and not self.gives_the_same(use.target, converted, was_coroutine=True)):
            return "await"
        if is_result and not (use.is_today and use.kind == "session"):  # a response, or what a worker stores, needs it
            return "run" if {fate.kind for fate in self.uses.held.fates(use.code)} == {"run"} else "await"
        kinds = {fate.kind for fate in self.fates(use) if not self._is_result_of_task(fate)}
        return "await" if kinds <= {"needed"} else "run" if kinds == {"run"} else "unknown"

    def _is_result_of_task(self, fate: Fate) -> bool:
        """
        Tell whether a task that is split, or a function in it, returns a value: a coroutine cannot be meant there.

        A worker stores what the task gives, and an earlier run has left all of the task as it was.
        """
        return isinstance(fate.node, libcst.Return) and self.is_in_split_task(fate.scope.name)

    def fates(self, use: Use | UntypedUse) -> frozenset[Fate]:
        """Return what is done with a coroutine; of what a route returns, FastAPI makes a response, which is no use."""
        found = self.uses.held.fates(use.code)
        if ROUTE not in self.roots.async_reasons.get(use.code.caller, ()):
            return found
        return frozenset(
            fate for fate in found if fate.scope is not use.code.scope or not isinstance(fate.node, libcst.Return)
        )

    def gives_the_same(
        self, function: str, converted: Collection[str] | None = None, *, was_coroutine: bool = False
    ) -> bool:
        """
        Tell whether a function that is converted gives, when it is awaited, what awaiting its result gave before.

        It does when each of its ``return`` statements is a call that gets an ``await``. One that returns a task gives
        the task, which has to be awaited still. With ``was_coroutine``, each of these calls gave a coroutine before.
        """
        key = (function, converted, was_coroutine)
        if key not in self._answers:
            self._answers[key] = self._gives_the_same(function, converted, was_coroutine=was_coroutine)
        return self._answers[key]

    def _gives_the_same(self, function: str, converted: Collection[str] | None, *, was_coroutine: bool) -> bool:
        pending, seen = [function], set()
        while pending:
            name = pending.pop()
            if name in seen:
                continue
            seen.add(name)
            definitions = [raw for one in self.families.of(name) for raw in self.symbols.definitions_of(one)]
            given = [value for raw in definitions for value in self.uses.held.returned(raw)]
            if was_coroutine and not given:
                return False
            for value in given:
                use = self.awaitable.get(value)
                if use is None or use.runner is not None or (was_coroutine and use.kind != "project"):
                    return False
                if not {fate.kind for fate in self.uses.held.fates(use.code)} <= {"needed"}:
                    return False
                if use.kind == "project" and use.target not in self.asynchronous:
                    if converted is not None and use.target not in converted:
                        return False
                    pending.append(use.target)
        return True

    # -- calls -------------------------------------------------------------------------------------------------

    def in_loop(self, edge: CallEdge) -> bool:
        """Tell whether what is called runs in the event loop, with an async session, when the caller does."""
        if edge.kind == "run_sync" or edge.node in self.uses.in_run_sync:
            return False
        is_mixed = self.gives_both(edge) or not self.on_both_sides.isdisjoint(self.uses.taken.get(edge.node, ()))
        return is_mixed or not self.passes_sync(edge.node)

    def passes_sync(self, call: libcst.CSTNode) -> bool:
        """Tell whether a call passes a session that is sync for certain: its own, or one of a pinned function."""
        return call in self.uses.sync_calls or not self.pinned.keys().isdisjoint(self.uses.taken.get(call, ()))

    def _only_with_sync(self) -> set[str]:
        """Return the background tasks that are given a sync session wherever they are added."""
        added: dict[str, bool] = {}
        for edge in self.edges:
            is_sync = self.passes_sync(edge.node) and not self.gives_both(edge)
            added[edge.callee] = added.get(edge.callee, True) and is_sync
        reasons = self.roots.async_reasons
        return {name for name, is_sync in added.items() if is_sync and set(reasons.get(name, ())) == {BACKGROUND_TASK}}

    def _find_leads(self) -> dict[str, tuple[str, ...]]:
        """Return ``leads_to``, and find the functions on both sides, whose closures lead there too."""
        taken = (*self.uses.taken.values(), *(use.takes for use in self.uses.uses))
        owners = frozenset().union(*taken) & self.pinned.keys()
        while True:
            leads = self.calls_that(self.in_loop, with_idle=False)
            found = owners & self._reached_by_async(leads) if owners else frozenset()
            if found == self.on_both_sides:
                return self._without_own_engines(leads)
            self.on_both_sides = frozenset(found)

    def _without_own_engines(self, leads: dict[str, tuple[str, ...]]) -> dict[str, tuple[str, ...]]:
        """
        Return ``leads`` without the calls of tests that lead to what makes its own engine, and the application uses.

        Such a function runs in the event loop when async code of the application leads to it. When only sync code does,
        it works in the test as it did, unless the test gives it a session, which it may pass on.
        """
        edges = [edge for edge in self.graph.edges if edge.caller != edge.callee]
        used = {edge.callee for edge in edges if edge.module not in self.test_modules}
        used |= {ref.function for ref in self.graph.references if ref.module not in self.test_modules}
        own = {name for name in used if not self.is_test_code(name) and self._makes_its_own(name)}
        in_test_modules = (edge for edge in edges if edge.callee in own and edge.module in self.test_modules)
        own -= {edge.callee for edge in in_test_modules if self._gives_async(edge)}
        if not own:
            return leads
        in_tests = {name for name in self.symbols.functions if self.is_test_code(name)}
        return {
            name: tuple(callee for callee in found if callee not in own) if name in in_tests else found
            for name, found in leads.items()
        }

    def _gives_async(self, edge: CallEdge) -> bool:
        """Tell whether a call passes a session, engine or the like that is or becomes async."""
        origins, scope = self.symbols.origins, self.symbols.scope_named(edge.caller, edge.module, edge.span)
        given = given_to(edge.node) if isinstance(edge.node, libcst.Call) else ()
        return any(origins.value(node, scope).state == State.ASYNC for node in given)

    def _makes_its_own(self, name: str) -> bool:
        """Tell whether a function uses sessions and the like, all of which functions make in sight."""
        factories, uses = self.uses.factories, self.with_sessions.get(name, ())
        needs = {need for use in uses for need in use.needs}
        are_local = all(isinstance(factories[need].code.owner, FunctionInfo) for need in needs if need in factories)
        return bool(uses) and are_local and not self.uses_given_session(name)

    def _reached_by_async(self, leads: Mapping[str, Sequence[str]]) -> set[str]:
        """
        Return what async code leads to, when all that can be converted is: also what no root leads to.

        A function that awaits something, or calls one that does, runs in the event loop once it is converted, and so do
        the methods that are converted with it.
        """
        starts, awaiting = {*self.loop_starts, *self.forced}, set(self.await_kwik)
        while True:
            pending = list(awaiting)
            while pending:
                name = pending.pop()
                if name in self.symbols.functions and name not in starts | self.outside and name not in self.pinned:
                    starts.add(name)
                    pending += (*self.callers.get(name, ()), *self.families.of(name))
            reached = set(nearest({name: name for name in starts}, leads, without=self.apart))
            more = {name for name in reached if self._uses_session(name)} - awaiting
            if not more:
                return reached
            awaiting |= more

    def _uses_session(self, name: str) -> bool:
        """Tell whether a function uses a session, or is converted because a wrapper around it does."""
        around = (one for one in self.wrapped.get(name, ()) if one not in self.idle.get(name, ()))
        return name in self.needed_by_wrappers or any(one in self.session_uses for one in (name, *around))

    def passes_parameter(self, edge: CallEdge) -> bool:
        """
        Tell whether a call passes a parameter of the lambda or function around it, or is made on one.

        For a function that SQLAlchemy calls, that may be its sync session.
        """
        lambdas = [node for node in edge.within if isinstance(node, libcst.Lambda)]
        around = self.symbols.function_of.get(self.symbols.scope_named(edge.caller, edge.module, edge.span))
        if lambdas:
            own = {param.name.value for _, param in parameters_of(lambdas[-1].params)}
        elif around is not None:
            own = {parameter.name for parameter in around.parameters}
        else:
            return False
        return isinstance(edge.node, libcst.Call) and any(_starts_from(node, own) for node in given_to(edge.node))

    def calls_that(
        self, follow: Callable[[CallEdge], bool], *, with_threads: bool = True, with_idle: bool = True
    ) -> dict[str, tuple[str, ...]]:
        """
        Return what each function may run: what it calls, what it gives to a function that calls it, and overrides.

        ``reachable_from`` follows calls alone, and functions that are passed on are no calls; ``sorted(key=f)`` is.
        The decorators of a task are left out: what they do around it runs in the worker, not in the loop of its body.
        """
        found: dict[str, dict[str, None]] = {}
        for edge in self.graph.edges:
            if follow(edge) and (with_threads or edge.kind != "thread"):
                found.setdefault(edge.caller, {})[edge.callee] = None
        handed = {call.reference: call for call in self.uses.handed}
        for reference in self.graph.references:
            is_run = consumer_of(reference, self.symbols) in CALLED and (
                with_threads or not is_run_in_thread(reference, self.symbols)
            )
            is_run = is_run and not self._gets_own_session(reference)
            # What another method of its class does with a private method is all that is ever done with it.
            is_helper = reference.function in self.roots.helpers
            is_followed = reference not in handed or follow(handed[reference].edge)
            if (is_run or is_helper) and is_followed:
                found.setdefault(reference.holder, {})[reference.function] = None
        wrappers = {name: others for name, others in self.graph.wrappers.items() if name not in self.found_tasks}
        for table in (self.graph.overrides, wrappers):
            for name, others in table.items():
                found.setdefault(name, {}).update(dict.fromkeys(others))
        for name, others in self.idle.items() if not with_idle else ():
            found[name] = {callee: None for callee in found[name] if callee not in others}
        return {name: tuple(callees) for name, callees in found.items()}

    def _gets_own_session(self, reference: ValueReference) -> bool:
        """
        Tell whether a thread has a function in sight call one that has a session there, and none of the async code.

        The code that starts a thread leads to what runs there: it may use a session of the async code, and cannot
        await. It does not when a function in sight calls it, and all that is in sight there is sync, or of an engine
        that is made there too: what the thread gives that function, what this gives on for it, and what a method has a
        name of in its object. There, what kwik makes for threads alone counts as sync too. With nothing of the kind in
        sight, it does not lead to a function that gets something and says that it takes a session; any other one may
        make its own, as when the thread calls it.
        """
        node, thread = self.references.passing(reference)
        made, origins = self.threads.get(thread), self.symbols.origins
        if made is None:
            return False
        scope = self.symbols.scope_named(reference.holder, reference.module, reference.span)
        calls = [*self.references.calls_in(made, node, scope)]
        given = [origins.value_for(one, at.scope, known) for at, call, known in calls for one in given_to(call)]
        around = [origins.value(one, scope) for one in given_to(made)]
        found = [part for value in (*around, *given) for _, part in origins.sessions_in(value)]
        parameters = self.symbols.functions[reference.function].parameters
        takes = bool(given) and any(one.type in names.ASYNC_CLASSES for one in parameters)
        if isinstance(reference.node, libcst.Attribute):
            own = self._object_factories.used_by(reference.function, origins.value(reference.node.value, scope))
            takes = takes or bool(own)
            found += [part for part in own if not self._object_factories.stays_sync(part)]
        makers = self.references.given_in(made, node, scope)
        return bool(calls) and (takes or bool(found)) and all(_is_sync_in(makers, part) for part in found)

    @cached_property
    def _object_factories(self) -> ObjectFactories:
        starts = [*self.roots.async_roots, *self.asynchronous]
        return ObjectFactories(self.symbols, self.graph, self.uses, starts)

    def _idle_awaits(self, function: str) -> bool:
        """Tell whether a sync variant around a function uses a session or a coroutine, not counting the function."""
        uses = {use.holder for use in self.uses.uses if use.kind != "project" and use.place != "run_sync"}
        reached = nearest({name: name for name in self.idle[function]}, self.called, without={function})
        return not (uses | self.forced).isdisjoint(reached)

    def _given_awaits(self, function: str) -> bool:
        """Tell whether a wrapper uses, as a session, a parameter that only the function says to be one."""
        info = self.symbols.functions[function]
        reader = UntypedReader(self.symbols, self.graph, self.uses, frozenset(), frozenset())
        return any(
            use.code.caller == around.wrapper.name and use.missing is None
            for around in self.uses.decorators.of(info).wrappers
            if around.wrapper is not None
            and around.wrapper.node.asynchronous is None
            and (given := given_to_wrapper(around.wrapper, around.calls, info, self.symbols))
            for use in reader.read((), [(around.wrapper, given)])
        )

    def awaiting(self, holder: str) -> Sequence[str]:
        """Return what is converted when code in ``holder`` awaits: for a wrapper, what it is around."""
        return self.around.get(holder, (holder,))

    def _reaching(self) -> frozenset[str]:
        """Return the functions that lead to the use of a coroutine if everything that can be converted is."""
        callers = callers_in(self.calls_that(lambda edge: edge.kind != "run_sync"))
        found: set[str] = set()
        pending = [use.holder for use in self.uses.uses if use.kind != "project" and use.place != "run_sync"]
        pending += self.forced
        while pending:
            name = pending.pop()
            if name not in found:
                found.add(name)
                pending += callers.get(name, ())
        return frozenset(found)

    # -- the sync side -----------------------------------------------------------------------------------------

    def _sync_side(self) -> tuple[dict[str, str], dict[CallSite, str], dict[str, list[Shared]]]:
        """
        Return the pinned functions, each with the root that is nearest, and what sync roots do with factories.

        The second value has the factories that the sync side of a root calls, which stay sync. The third has, for each
        function or module on that side, the places that read what a module or class makes: when async code uses the
        factories of it, they are rewritten all the same.

        Tests keep only each other sync: the application is converted as if they were not there.
        """
        roots = {name: name for name in self.kept}
        for edge in self.graph.edges:
            is_function = edge.caller in self.symbols.functions
            if is_function or self.is_for_tests(edge.module, edge.callee):
                continue
            if self.config.matches_keep_sync(edge.caller):
                roots[edge.callee] = min(edge.caller, roots.get(edge.callee, edge.caller))
        given: dict[str, str] = {name: name for name in self.with_sync_session}
        for edge in self.edges:
            in_lambda = edge.node in self.uses.in_run_sync and self.passes_parameter(edge)
            is_sync = edge.node in self.uses.sync_calls or in_lambda
            if is_sync and not self.is_for_tests(edge.module, edge.callee):
                given[edge.callee] = min(edge.caller, given.get(edge.callee, edge.caller))
        self.sync_roots = frozenset(roots.values())
        """The labels of the sync side that stand for code that stays sync; the others give a sync session."""
        starts = given | roots
        pinned = self._pinned_by(starts)
        while (more := self._given_by_closures(pinned)).keys() - starts.keys():
            starts = more | starts
            pinned = self._pinned_by(starts)
        self.sole_roots = self._sole_roots({n: label for n, label in starts.items() if n not in self.keeping_own})
        by_roots = self._pinned_by(roots)
        self.on_kept_side = by_roots.keys()
        """The functions that the sync roots lead to, and these: they need sync engines and sessions of their own."""
        failing = {
            site: label
            for site, factory in self.uses.factories.items()
            if site not in self.generic and (label := self._keeps_sync(factory, by_roots)) is not None
        }
        failing = {site: calls[0].caller for site, calls in self.given_sync[False].items()} | failing
        shares = {
            name: self._shared_by(info.node.body, info.scope) for name in by_roots for info in self._definitions(name)
        }
        for module, scope in self.symbols.module_scopes.items():
            if self.config.matches_keep_sync(module):
                shares[module] = self._shared_by(self.symbols.index.modules[module].wrapper.module, scope)
        return pinned, failing, {name: found for name, found in shares.items() if found}

    @cached_property
    def given_sync(self) -> dict[bool, dict[CallSite, list[Site[libcst.CSTNode]]]]:
        """
        The factories that get a sync engine or session of a caller of their function, with the calls that give it.

        The key tells whether these calls are in the tests.
        """
        starts: dict[bool, list[Scope]] = {False: [], True: []}
        for scope in (*self.symbols.function_of, *self.symbols.module_scopes.values()):
            starts[scope.module in self.test_modules].append(scope)
        return {of_tests: self._sync_reader.given_sync(scopes) for of_tests, scopes in starts.items()}

    @cached_property
    def _sync_reader(self) -> SyncReader:
        return SyncReader(self.symbols, self.graph, self.uses)

    @property
    def reached_with_sync(self) -> set[str]:
        """The functions that calls give a sync object, or an object that has one, also through other functions."""
        return self._sync_reader.reached

    def _given_by_closures(self, pinned: Mapping[str, str]) -> dict[str, str]:
        """
        Return the functions that a closure of a pinned one gives its session to, each with the root of that one.

        What the callers of the outer function give is sync, wherever the closure runs. So is what a pinned function
        gives to one that is ``async def`` already, as in ``asyncio.run(load(session))``.
        """
        found: dict[str, str] = {}
        for edge in self.edges:
            givers = set(self.uses.taken.get(edge.node, ()))
            if edge.callee in self.asynchronous and edge.caller in pinned and self.hands_on(edge):
                givers.add(edge.caller)
            labels = [pinned[name] for name in givers if name in pinned]
            if labels and not self.is_for_tests(edge.module, edge.callee):
                found[edge.callee] = min(*labels, found.get(edge.callee, labels[0]))
        return found

    def hands_on(self, edge: CallEdge, giver: str | None = None) -> bool:
        """
        Tell whether a call passes a session or the like that the callers of the code around it give, a sync one.

        With ``giver``, a function around that code, it is one that the callers of this function give. They give none to
        a function whose sessions and the like all come from dependencies.
        """
        giver = giver or edge.caller
        parameters = self.symbols.functions[giver].parameters if giver in self.symbols.functions else ()
        if self.is_injected(giver):
            return False
        is_async = any(
            self.symbols.is_subclass(parameter.type or "", cls)
            for parameter in parameters
            for cls in names.ASYNC_CLASSES.values()
        )
        own = Handed(giver)
        return not is_async and any(
            own in part.conditions and not self.uses.sites_of(part) for part in self.passed_as_async(edge)
        )

    def is_injected(self, function: str) -> bool:
        """Tell whether dependencies give a function all its parameters that are sessions and the like, or have one."""
        info, origins = self.symbols.functions.get(function), self.symbols.origins
        places = [
            place
            for place, parameter in enumerate(() if info is None else info.parameters)
            if parameter.type in names.ASYNC_CLASSES or origins.may_have_session(parameter.type or "")
        ]
        raw = None if info is None or not places else self.symbols.raw_functions[info.scope]
        return raw is not None and all(origins.is_injected(raw, place) for place in places)

    def passed_as_async(self, edge: CallEdge) -> Iterator[Value]:
        """Yield the sessions, engines and the like in what a call passes to parameters that have async ones."""
        origins, scope = self.symbols.origins, self.symbols.scope_named(edge.caller, edge.module, edge.span)
        for function in self.symbols.definitions_of(edge.callee) if isinstance(edge.node, libcst.Call) else ():
            info = self.symbols.function_of[function.scope]
            types = {parameter.name: parameter.type for parameter in info.parameters}
            if info.scope.self_name is not None:
                types[info.scope.self_name] = info.class_name
            for name, value in origins.passed(function, edge.node, scope):
                own = origins.sessions_in(origins.value(libcst.Name(name), function.scope), types.get(name))
                if any(part.state == State.ASYNC for _, part in own):
                    yield from [part for _, part in origins.sessions_in(value, types.get(name))] or [value]

    def _module_of(self, function: str) -> str:
        return self.symbols.functions[function].module

    def _is_beyond(self, starts: Mapping[str, str]) -> frozenset[str]:
        """
        Return the functions that the sync side does not enter: they are forced or run in an event loop.

        A task that is split starts one itself, whoever calls it.
        """
        return self.forced | self.split_tasks | (self.asynchronous - starts.keys())

    def _pinned_by(self, starts: Mapping[str, str]) -> dict[str, str]:
        own, starts = self._of_classes(starts), {n: label for n, label in starts.items() if n not in self.keeping_own}
        application = {name: label for name, label in starts.items() if self._module_of(name) not in self.test_modules}
        without = self._is_beyond(starts)
        outside = {name for name in self.symbols.functions if self._module_of(name) not in self.test_modules}
        found = nearest(starts, self.called, without=without | outside)
        return own | found | nearest(application, self.called, without=without)

    def _of_classes(self, starts: Mapping[str, str]) -> dict[str, str]:
        """Return the tests that are left, and the methods that a library calls with what they lead to of their own."""
        found = {name: starts[name] for name in sorted(self.keeping_own) if name in starts}
        pending, beyond = [name for name in found if self.kept.get(name) == EXTERNAL_OVERRIDE], self._is_beyond(starts)
        while pending:
            name = pending.pop()
            cls = self.symbols.functions[name.partition(f".{LOCALS}.")[0]].class_name
            own = [callee for callee in self.called.get(name, ()) if callee.startswith(f"{cls}.")]
            new = [callee for callee in own if callee not in found and callee not in beyond]
            found |= dict.fromkeys(new, found[name])
            pending += new
        return found

    def _sole_roots(self, starts: Mapping[str, str]) -> dict[str, str]:
        """Return the functions of the sync side that only one start leads to, with that start."""
        without, several = self._is_beyond(starts), ""
        found: dict[str, str] = {}
        pending = [(name, name) for name in starts if name not in without]
        while pending:
            name, start = pending.pop()
            merged = start if found.get(name, start) == start else several
            if found.get(name) != merged:  # at most twice for each function
                found[name] = merged
                pending += [(callee, merged) for callee in self.called.get(name, ()) if callee not in without]
        return {name: start for name, start in found.items() if start != several}

    def _keeps_sync(self, factory: Factory, by_roots: Mapping[str, str]) -> str | None:
        """Return the sync root that keeps a factory sync: one that leads to its function, or its own module."""
        owner = factory.code.owner
        if isinstance(owner, FunctionInfo):
            return by_roots.get(owner.name)
        return factory.code.module if self.config.matches_keep_sync(factory.code.caller) else None

    def roots_outside(self, name: str) -> tuple[str, ...]:
        """Return the methods called by a library that lead to a function: all for a private one of their class."""
        if name not in self.roots.helpers:
            root = self.sole_roots.get(name, "")
            return (root,) if self.kept.get(root) == EXTERNAL_OVERRIDE else ()
        callers: dict[str, list[str]] = {}
        for caller, callees in self.called.items():
            for callee in callees:
                callers.setdefault(callee, []).append(caller)
        reached = nearest({name: name}, callers, without=self.forced)
        return tuple(sorted(one for one in reached if self.kept.get(one) == EXTERNAL_OVERRIDE))

    def _definitions(self, name: str) -> Iterator[FunctionInfo]:
        for info in self.symbols.redefinitions.get(name, (self.symbols.functions[name],)):
            if isinstance(info, FunctionInfo):
                yield info

    def _shared_by(self, node: libcst.CSTNode, scope: Scope) -> list[Shared]:
        """
        Return the places in the code of a function or module that read what another module or class makes.

        A function that is named and not called, as in ``Depends(get_db)``, reads nothing.
        """
        found = []
        for expression, name in names_in(node, scope, self.symbols):
            if not self.symbols.variable_bindings(name):
                continue  # what a function makes is reported there
            factories = self.makes(expression, scope)
            shared = frozenset(
                site
                for site in factories
                if site in self.uses.factories and not isinstance(self.uses.factories[site].code.owner, FunctionInfo)
            )
            if shared:
                span = self.symbols.span_of(scope.module, expression)
                found.append(Shared(CallSite(scope.module, *astuple(span)), name, shared))
        return found

    # -- factories ---------------------------------------------------------------------------------------------

    def _only_makes(self, factory: Factory) -> bool:
        """Tell whether a plain function returns or yields what a factory in it makes, and does nothing else with it."""
        owner = factory.code.owner
        if not isinstance(owner, FunctionInfo) or owner.name in self.outside:
            return False
        others = [use for use in self.by_holder.get(owner.name, ()) if use.code.node not in self.fixtures.tables]
        if any(factory.site in use.needs for use in others if not use.is_done):
            return False
        raw = self.symbols.raw_functions[owner.scope]
        return any(factory.site in self.makes(node, owner.scope) for node in (*raw.returned, *raw.yielded))

    @cached_property
    def generic(self) -> frozenset[CallSite]:
        """
        The calls of what a function is given, as in ``return function()``, that only a caller shows to make a session.

        It is of the kind that this caller needs, so they never fail, and none of them has to be rewritten.
        """
        found = set()
        for site, factory in self.uses.factories.items():
            raw = self.symbols.raw_functions.get(factory.code.scope)
            node, scope = factory.code.node, factory.code.scope
            if raw is None or self.symbols.origins.value(node, scope).state == State.ASYNC:
                continue
            if any(value_behind(one, scope, self.symbols) is node for one in (*raw.returned, *raw.yielded)):
                found.add(site)
        return frozenset(found)

    def makes(self, expression: libcst.BaseExpression, scope: Scope) -> frozenset[CallSite]:
        """Return the factories of a session, or of those in an object: not of the data that was read from one."""
        value = self.symbols.origins.value(expression, scope)
        while value.item is not None and value.cls is None:
            value = value.item  # a container is made for what is in it
        is_kept = value.state == State.ASYNC or value.cls is not None
        return self.uses.sites_of(value) if is_kept else frozenset()


def callers_in(table: Mapping[str, Iterable[str]]) -> dict[str, list[str]]:
    """Return, for each name that ``table`` has functions lead to, these functions."""
    found: dict[str, list[str]] = {}
    for name, others in table.items():
        for other in others:
            found.setdefault(other, []).append(name)
    return found


def _around(name: str) -> Iterator[str]:
    """Yield a name and those of the functions it is defined in."""
    separator = f".{LOCALS}."
    parts = name.split(separator)
    yield from (separator.join(parts[:count]) for count in range(1, len(parts) + 1))


def _starts_from(node: libcst.BaseExpression, starts: Collection[str]) -> bool:
    while isinstance(node, libcst.Attribute):
        node = node.value
    return isinstance(node, libcst.Name) and node.value in starts


def _is_sync_in(scopes: Collection[Scope], value: Value) -> bool:
    """Tell whether a session or the like is sync, or some functions make it of an engine that they make too."""
    made = [getattr(need, "factory", "") for need in value.conditions if getattr(need, "scope", None) in scopes]
    is_own = any(names.FACTORY_RESULTS.get(one) == names.ENGINE for one in made)  # nothing else has it
    return value.state == State.SYNC or (is_own and len(made) == len(value.conditions))


def nearest(
    starts: Mapping[str, str], called: Mapping[str, Sequence[str]], *, without: Collection[str] = ()
) -> dict[str, str]:
    """
    Return the functions that ``starts`` lead to, each with the label of the start that is the fewest calls away.

    The first label by name counts when there are several, so the order of the calls does not. Functions in ``without``
    are not entered.
    """
    found = {name: label for name, label in starts.items() if name not in without}
    level = dict(found)
    while level:
        following: dict[str, str] = {}
        for name, label in level.items():
            for callee in called.get(name, ()):
                if callee not in found and callee not in without:
                    following[callee] = min(label, following.get(callee, label))
        found |= following
        level = following
    return found


@dataclass(frozen=True)
class Solution:
    """The largest conversion that is consistent, for one choice of what is pinned."""

    converted: frozenset[str]
    running: frozenset[str]
    inside: frozenset[str]
    """What ``async def`` code runs in its own thread, pinned or not: a route that stays ``def`` has one to itself."""
    failed: frozenset[CallSite]
    stays: Mapping[str, Stay]
    """What keeps a function sync, itself or its family; nothing for one that may be converted."""


def solve(facts: Facts, *, with_pins: bool) -> Solution:
    """
    Apply the rules; without the pins, the sync side keeps only its roots sync, and no factory.

    What async code reaches through a sync root counts then as well.
    """
    stays = _stays(facts, facts.pinned if with_pins else {})
    outside = facts.outside if with_pins else facts.apart
    failed = set(facts.failing) if with_pins else set()
    while True:
        converted, running, inside = _convert(facts, stays, outside, failed, facts.pinned if with_pins else {})
        pending = [
            site
            for site, factory in facts.uses.factories.items()
            if site not in failed and site not in facts.generic
            if not is_made_for_async(facts, factory, converted) or factory.needs & failed
        ]
        if not pending:
            sets = (frozenset(found) for found in (converted, running, inside, failed))
            return Solution(*sets, stays)
        while pending:
            site = pending.pop()
            if site not in failed:
                failed.add(site)
                pending += facts.dependents.get(site, ())


def own_stay(facts: Facts, name: str, pinned: Mapping[str, str]) -> Stay | None:
    """Return what keeps a function sync by itself, whatever its family."""
    if facts.kept.get(name) == EXTERNAL_OVERRIDE:
        return Stay("external", name)
    if name in facts.excluded:
        return Stay("excluded", name)
    if name in facts.tasks or name in facts.in_task:
        return Stay("task", name)
    if name in facts.sync_only:
        return Stay("context", name, facts.sync_only[name])
    label = pinned.get(name) or (name if name in facts.kept else None)
    return None if label is None else Stay("sync", name, label)


def _stays(facts: Facts, pinned: Mapping[str, str]) -> dict[str, Stay]:
    """
    Return what keeps each function sync: one method keeps its whole family so, but one in the tests only itself.

    A family that is in the tests as a whole has no other member.
    """
    found: dict[str, Stay] = {}
    own = {
        name: stay
        for name in facts.symbols.functions
        if name not in facts.forced and name not in facts.asynchronous
        if (stay := own_stay(facts, name, pinned)) is not None
    }
    for name, stay in own.items():
        family = facts.families.of(name)
        if name in found or len(family) == 1:
            found.setdefault(name, stay)
            continue
        outside = [member for member in family if not facts.is_test_code(member)]
        counting = [own[member] for member in outside or family if member in own]
        if not counting:
            found[name] = stay
            continue
        first = min(counting, key=lambda item: (STAY_KINDS.index(item.kind), item.function))
        found |= {member: first for member in family if member not in facts.asynchronous}
    return found


def _convert(
    facts: Facts, stays: Mapping[str, Stay], outside: Collection[str], failed: set[CallSite], pinned: Collection[str]
) -> tuple[set[str], set[str], set[str]]:
    """
    Return the converted functions, those that run in the event loop, and those that ``async def`` code runs.

    What a closure takes from a ``pinned`` function is no async session, wherever the closure runs.
    """
    converted: set[str] = set()
    running: set[str] = set()
    inside: set[str] = set()

    def may_convert(name: str) -> bool:
        return name in facts.symbols.functions and name not in facts.asynchronous and name not in stays

    def own(name: str) -> tuple[str, ...]:
        """Return a function with the wrappers that run around it: what they await converts it."""
        wrappers = facts.wrapped.get(name, ())
        return (name, *(wrapper for wrapper in wrappers if wrapper not in facts.idle.get(name, ())))

    pending: list[tuple[str, set[str]]] = [(name, running) for name in facts.loop_starts]
    pending += [(name, converted) for name in (*facts.forced, *facts.with_tables, *facts.session_dependencies.alone)]
    pending += [(name, converted) for holder in facts.await_kwik for name in facts.awaiting(holder)]
    # Code that is not followed calls these in the event loop, where they cannot start another one.
    pending += [(name, inside) for name in facts.roots.async_roots if facts.config.names_async_root(name)]
    while pending:
        name, found = pending.pop()
        if name in found or (not may_convert(name) if found is converted else name in outside):
            continue
        found.add(name)
        if found is converted:
            pending += [(member, converted) for member in facts.families.of(name)]
            pending += [
                (caller, converted) for holder in facts.callers.get(name, ()) for caller in facts.awaiting(holder)
            ]
            pending += [(name, running), (name, inside)]
        elif found is running:
            pending += [(callee, running) for callee in facts.leads_to.get(name, ())]
            if name in facts.asynchronous:
                pending.append((name, inside))
            uses = [use for holder in own(name) for use in facts.session_uses.get(holder, ())]
            is_given = any(use.needs.isdisjoint(failed) and (use.needs or use.takes.isdisjoint(pinned)) for use in uses)
            if name in facts.needed_by_wrappers or is_given:
                pending.append((name, converted))
        else:
            pending += [(callee, inside) for callee in facts.leads_directly_to.get(name, ())]
            if not facts.starts_loop.isdisjoint(own(name)):
                pending.append((name, converted))
    return converted, running, inside


def is_made_for_async(facts: Facts, factory: Factory, converted: set[str]) -> bool:
    """Tell whether the place of a factory lets it make an async object."""
    owner = factory.code.owner
    if owner is not None and owner.name in facts.in_task:
        return False
    if not isinstance(owner, FunctionInfo) or owner.name in facts.fixtures.replacing:
        return True
    if factory.site in facts.makers | facts.following:
        return True
    return owner.is_async or owner.name in converted or owner.name in facts.split_tasks
