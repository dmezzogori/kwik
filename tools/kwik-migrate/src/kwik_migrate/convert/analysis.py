"""
Which functions become coroutines, which calls are awaited, and what is reported instead.

The rewrite follows this data alone, so it has to be consistent: a function that is converted has all its callers
awaited or reported, and an ``await`` stands only where Python allows one.

**What is given.** The calls and roots of the project (``roots``); the uses, places that may need an ``await`` or an
``async with`` (``uses``); the families, methods that override each other (``families``); and these sets, which do not
depend on what is converted:

- ``forced``: the functions that kwik awaits, with their families. They are always converted.
- the sync side: what is reached from a function that has to stay sync. It starts at the sync roots, at the code of a
  ``keep_sync`` module, at the functions that SQLAlchemy calls with a sync session, and at each function that is given
  a session that is sync for certain: by a call, by what calls it when it is passed on, or by a closure that takes it
  from a pinned function around it. It does not go through forced functions nor through those that are ``async def``
  already, whose body runs in an event loop, unless a pinned function gives them its session. Its functions are pinned.
  It is found before anything is converted, so a pinned function never becomes a coroutine, and a forced one is never
  pinned. Tests pin only code of tests, and a method in the tests that a library calls, as one of ``unittest``, only
  code of its class: others may share the rest.
- the functions that stay sync because of what they are (``contexts``), the tasks of Celery (``tasks``) and those that
  work on a sync connection.

A family with a member in one of the last two sets stays sync as a whole, unless it is forced. What the tests do says
nothing of the application: neither a callback in a test nor a fake there keeps a function outside the tests sync.

The plain wrappers of decorators are among those that stay sync, because they may be around sync functions too
(``wrappers``, ``decorators``). When one would await, the function it is around is converted instead, so that an
``async def`` wrapper can be chosen for it; the calls of the function are awaited, and the wrapper is one finding unless
it only gives the coroutine back.

**The rules**, for a set of factories of sessions that are taken as rewritten:

1. A forced function is converted.
2. A function runs in the event loop when an async root, a converted function or an ``async def`` leads to it, not
   counting the calls that go through ``run_sync`` or pass a sync session. One that passes an async session as well
   counts: it leads to the function from both sides. A test does not lead to a function that makes its own engine and
   that the application calls: whether it runs in the event loop is for the application to say.
3. A function that may be converted is, when code directly in its body calls a coroutine of kwik or a converted
   function; or awaits or enters a session, provided it runs in the event loop and the factories of the session are
   rewritten; or calls ``asyncio.run``, provided ``async def`` code runs it with no thread between, where that fails.
   A session that a closure takes from a pinned function is a sync one, wherever the closure runs.
4. When a method is converted, so is its family.

They only add functions, so they have a least result, the same in whatever order they are applied.

**The factories.** At first every factory counts as rewritten. One fails when it is not in a function that is converted
or ``async def`` already, nor in one that only makes the object (it returns or yields it, and has no use of it that must
be awaited), nor at the level of a module or class; when it is in a function that a sync root leads to, or in a module
that stays sync; or when a factory it is given fails. The rules are then applied again from nothing without the failed
ones. A factory fails once and more conversions never make one fail, so this ends, with the largest set of factories
that is consistent. Of these, the ones that a session of async code comes from are rewritten, with all they depend on
and all that depends on them, also when a caller gives them the engine. Code on the sync side that uses what a module
makes with one is then reported.

**Fixtures.** What the graph of the fixtures adds is given (``fixpoint.FixtureCalls``): the calls of functions that
fixtures give, which are calls like any other; the functions of the tests that take the place of each other, which are
a family; and the fixtures in the place of those of kwik, whose session or engine kwik itself uses. A function of the
tests that creates or drops tables on an engine is converted when that engine becomes async for another reason, which is
known once the factories are; the rules are then applied again with it.

**Tests of sync code.** A test that gives an async session to the sync side, directly or in an object, cannot be right,
and one that may do so is treated alike (``given_to_sync``). It is a sync root of its own then, with one finding, and
nothing in it changes: by hand it gets a sync session, or runs the sync side through its async one. That is known once
the factories are, and the facts are then read again without what the graph of the fixtures says of its code. There are
only more of them each time, so this ends. A fixture is converted all the same: other tests may need what it gives.

**Twice.** Everything is done once as if the sync side pinned nothing. What is converted then and not with the pins was
kept sync by them: such a function that an async root leads to, other than a test, has to be split by hand. So has one
whose closures use what both sides give it, one that SQLAlchemy calls with a sync session and async code with its own,
and one that gives both sides a transaction.

**The next run.** It takes the converted project as it is, so it changes nothing: what is ``async def`` is not
converted, and what is awaited is done. When the project has changed in between, more code may be converted, and that
code awaits what an earlier run made ``async def``; such a call alone converts nothing. The annotations need the reports
of the run before, which are found again as if what is ``async def`` were converted now. So the plain function that a
library calls keeps ``session: Session`` when it keeps a coroutine and is given an async session, without a finding:
that breaks nothing, and it cannot be told from one that was reported.

What the run before has left to be edited has a finding again, as long as it is there. Two questions tell, whoever made
the change: whether a function is a coroutine because of a conversion (``Facts.already``), and whether a session or an
engine is of an async class by now (``Origins.is_async_today``). The rules for what is given away, for wrappers, fakes,
entry points, factories and sync sessions ask them. Code that somebody has corrected, or has written for 2.0, looks the
same but for its ``await``, so such a finding needs something in sight that drops the coroutine; where nothing in sight
calls a function, or the coroutine goes to code that is not in sight, it is a ``CV011``. There is none again for what
only had to be checked, for a function that kwik or another library that awaits it gets, for one that a function gives
back, whose calls have their own findings, for one that only a test names, and for an async engine that code only names
or hands on. An async generator is no coroutine: only what reads one as a sync one is wrong.

Each use of a coroutine that is not awaited is a ``Blocked`` with the code of the finding that covers it. The entries of
``CV011``, ``CV020``, ``CV022``, ``CV026``, ``CV031`` and ``CV054`` are made here; those of the other codes are made
later from the same data.
"""

from __future__ import annotations

from copy import copy
from dataclasses import astuple, dataclass, field, replace
from functools import cached_property, partial
from itertools import pairwise
from typing import TYPE_CHECKING, cast

import libcst
from libcst import matchers

from kwik_migrate.convert import findings, names
from kwik_migrate.convert.aliases import retyped_elsewhere
from kwik_migrate.convert.annotations import RETYPED, Annotations
from kwik_migrate.convert.arguments import argument, keeps_order, run_elsewhere
from kwik_migrate.convert.beside_session import tasks_to_leave
from kwik_migrate.convert.blocking import BlockingCalls
from kwik_migrate.convert.blocking_reach import Reach
from kwik_migrate.convert.called import runs_given
from kwik_migrate.convert.calls import is_finalizer
from kwik_migrate.convert.class_checks import class_checks
from kwik_migrate.convert.contexts import (
    BRIDGED,
    EVENT_HANDLER,
    FINALIZER,
    GENERATOR,
    RUN_SYNC,
    STORE_FACTORY,
    WRAPPER,
    consumer_of,
)
from kwik_migrate.convert.coroutines import WORST, Coroutines, gives_plain_value
from kwik_migrate.convert.fixpoint import Facts, FixtureCalls, _around, callers_in, nearest, own_stay, solve
from kwik_migrate.convert.flow import Flow, Transactions
from kwik_migrate.convert.given_to_sync import SyncCodeReader, context_session
from kwik_migrate.convert.held_managers import HeldManagers
from kwik_migrate.convert.hidden_names import HiddenNames
from kwik_migrate.convert.kept_objects import is_followed, kept_values, reads
from kwik_migrate.convert.listeners import COMMIT, Listeners
from kwik_migrate.convert.loaded_modules import through_run_sync
from kwik_migrate.convert.loops import KEPT_RUNNER, THREADSAFE, TO_SYNC, in_its_place
from kwik_migrate.convert.origins import CONTEXT_SESSION
from kwik_migrate.convert.out_of_sight import OutOfSight
from kwik_migrate.convert.own_apps import OwnApps
from kwik_migrate.convert.patches import Patches
from kwik_migrate.convert.plain_lambdas import plain_lambdas
from kwik_migrate.convert.raised import find_raised
from kwik_migrate.convert.references import RIGHT, Kept, is_stub
from kwik_migrate.convert.resolve import CONVERTED_OWNERS, OWNERS, Resolved, resolve_call
from kwik_migrate.convert.roots import (
    ALREADY_ASYNC,
    CONFIGURED,
    EXTERNAL_OVERRIDE,
    FIXTURE,
    SEED,
    TEST,
    UNKNOWN_RECEIVER,
    is_lost_in_unittest,
)
from kwik_migrate.convert.scoped_sessions import ScopedSessions
from kwik_migrate.convert.scopes import LOCALS, Assigned, Entered
from kwik_migrate.convert.scripts import (
    CALLS_COMMAND,
    entry_points,
    find_commands,
    is_in_main,
    start_in_code,
    start_of_command,
    start_of_entry_point,
)
from kwik_migrate.convert.sites import parts_of
from kwik_migrate.convert.symbols import FunctionInfo
from kwik_migrate.convert.sync_objects import listened, may_be_inside, value_behind
from kwik_migrate.convert.sync_sessions import BEGIN, SyncSessions
from kwik_migrate.convert.tasks import is_task, loops_to_take_out
from kwik_migrate.convert.unresolved import UnresolvedCalls
from kwik_migrate.convert.untyped import LeftReader, UntypedReader, awaitable_name, given_to_wrapper
from kwik_migrate.convert.uses import CallSite, code_of, direct_offload, given_to
from kwik_migrate.convert.values import ASYNC, SYNC, State
from kwik_migrate.convert.wrappers import IN_A_THREAD, calls_of

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
    from collections.abc import Set as AbstractSet

    from kwik_migrate.convert.calls import CallEdge, ValueReference
    from kwik_migrate.convert.config import Config
    from kwik_migrate.convert.coroutines import Fate
    from kwik_migrate.convert.decorators import Around
    from kwik_migrate.convert.fixpoint import Solution
    from kwik_migrate.convert.given_to_sync import Arrival
    from kwik_migrate.convert.inference import FixtureAt
    from kwik_migrate.convert.kept_objects import KeptValue
    from kwik_migrate.convert.manifest import Manifest
    from kwik_migrate.convert.origins import Given
    from kwik_migrate.convert.raised import Raised
    from kwik_migrate.convert.roots import Roots
    from kwik_migrate.convert.scopes import RawFunction, Scope
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.convert.symbols import ClassInfo, Span, SymbolIndex
    from kwik_migrate.convert.sync_sessions import SyncSession
    from kwik_migrate.convert.tasks import Task
    from kwik_migrate.convert.untyped import UntypedUse
    from kwik_migrate.convert.uses import Factory, Use
    from kwik_migrate.convert.values import Value
    from kwik_migrate.report import Entry

__all__ = ["Analysis", "Blocked", "CallSite", "FixtureCalls", "analyse"]


@dataclass(frozen=True)
class Blocked:
    """
    A place where a coroutine is called, or a session is used or made, that is left as it is.

    ``code`` is that of the finding that covers it: ``entry`` when it is made here, and None when a later rule makes it
    from this data (``CV030``, ``CV034``, ``CV081``). Without a code nothing is reported: the ``holder`` is a task of
    Celery that is not split, or a function in one, which has a finding of its own, or works on a sync connection.
    ``within`` is the lambda or generator expression that cannot await. ``cause`` is the place that is covered instead,
    and then there is no entry: the call of a factory that is not rewritten, for a session that therefore stays sync,
    or a context manager of the project.
    """

    site: CallSite
    target: str
    holder: str
    code: str | None
    reason: str
    within: CallSite | None = None
    cause: CallSite | None = None
    fix: str | None = None
    """What to do, when it is not what its code says for the others."""
    entry: Entry | None = None
    sources: tuple[str, ...] = ()
    """What gives the sync one of an object that may be either, by its name in the project."""


@dataclass(frozen=True)
class Analysis:
    """What the conversion changes in a project, and what it leaves."""

    to_async: frozenset[str]
    """The functions that become ``async def``, every definition of each name; none of them is one already."""
    forced: frozenset[str]
    """
    Those of them that kwik awaits, with their families: methods in the place of a coroutine of kwik, those of a store,
    and what seeds the database.

    They are converted whatever calls them, also in a module that stays sync.
    """
    await_sites: dict[CallSite, str]
    """
    The calls that get an ``await``, with what they call. None of them is awaited already.

    What ``async with`` enters in the source is there when a function that is converted gives it.
    """
    enter_sites: dict[CallSite, str]
    """
    What a plain ``with`` enters and ``async with`` has to enter, with the method, context manager or class.

    A connection that a coroutine gives, as ``session.connection()``, is in none of the tables: it is started already,
    and the ``with`` is reported.
    """
    run_sites: dict[CallSite, str]
    """The calls whose coroutine is given to what runs it, as in ``asyncio.run(load())``: they get no ``await``."""
    loop_sites: dict[CallSite, str]
    """
    The calls that run a coroutine in an event loop of its own in converted functions, with what they run it with.

    That is ``asyncio.run`` or one of the others of ``loops``: an ``await`` of the coroutine takes their place.
    """
    offload_sites: dict[CallSite, str]
    """
    The calls that run a converted function, a coroutine of kwik or one of a session in a thread, which a call of the
    function replaces.

    ``names.THREAD_ONLY_KEYWORDS`` has the arguments that are for the thread and not for the function.
    """
    table_sites: dict[CallSite, str]
    """
    The calls in tests, as in ``metadata.create_all(engine)``, that ``run_sync`` of a connection has to run.

    ``tests_graph.FixtureRewrites`` applies them.
    """
    factory_sites: dict[CallSite, str]
    """The calls of factories of kwik that become calls of their async counterpart, in any function or module."""
    maker_calls: dict[CallSite, str]
    """The calls of a session factory that give an async session once it is rewritten: they need no edit."""
    listener_targets: dict[CallSite, str]
    """
    The objects that listeners of SQLAlchemy are put on and that are async, by their place, with the async class.

    Such an object has no events: the listener belongs on the sync one inside it (``names.SYNC_MEMBERS``). Where only
    some of the calls in sight give an async one, there is a ``CV030`` at the call of the listener, and no row.
    """
    passed_factories: frozenset[CallSite]
    """
    The places where a factory of kwik is a value, as in ``go(create_session)``: each has a ``CV011``.

    Only calls of a factory change, so what other code makes with it stays sync until that entry is followed.
    """
    split_needed: dict[str, tuple[str, str]]
    """The functions that both sides need: each with an async root and a sync root that lead to it."""
    sync_tests: dict[str, tuple[str, ...]]
    """
    The tests, or modules of tests, that stay sync in some place, with what they use there that becomes async.

    A method of a fake in the tests that stays sync is one too, with the method whose place it takes. Each has one
    ``CV054`` among the ``entries``.
    """
    missing: dict[libcst.CSTNode, Resolved]
    """
    The calls of a method that the async class lacks, where only the callers of the function show that it is one.

    In ``def fill(db): db.query(Book)`` that is ``query``. Of an object with a type, ``async_method`` tells it.
    """
    retyped_functions: dict[str, tuple[str, ...]]
    """
    The parameters whose annotation changes, by function, with ``return`` for what it returns or yields.

    These are all of them, in converted functions and in the others: what is not here keeps its annotation. The class
    is written in it, also as a part, as in ``list[Session]``; ``*args`` and ``**kwargs`` are named without stars.
    """
    retyped_attributes: dict[str, tuple[str, ...]]
    """The attributes in the body of a class that are annotated as a session or the like and hold an async one."""
    retyped_elsewhere: tuple[CallSite, ...]
    """
    The other annotations that change, by the place of the expression: of local and module variables, and of attributes
    that a method sets, and the values of type aliases that stand for async objects wherever they are used. Also the
    classes that code asks for, as in ``isinstance(x, Session)``, or names in ``cast``, of an object that is async.
    """
    class_questions: dict[CallSite, str]
    """
    The classes that code asks for, by their place, of an object of which nothing shows whether it is async.

    Each is the sync class of a session, session factory, engine or connection. An async object is not of it, so other
    code may run than before: a person has to look (``CV033``).
    """
    sync_only: dict[str, str]
    """The functions that cannot await because of what they are, with the reason."""
    pinned: dict[str, str]
    """The functions of the sync side, each with the root it is reached from."""
    in_event_loop: frozenset[str]
    """
    The functions that run in the event loop once the project is converted, converted or not; none is pinned.

    A test that is left is not among them, also when it is ``async def``: its session has to become a sync one.
    """
    in_async_code: frozenset[str]
    """The functions that ``async def`` code runs in its own thread, pinned or not: what blocks there blocks it."""
    excluded: frozenset[str]
    """The functions that work on a sync connection: they are not converted, and nothing is reported of them."""
    tasks: dict[str, Task]
    """The tasks of Celery."""
    stores: frozenset[str]
    """The classes that store auth sessions."""
    uncalled: tuple[str, ...]
    """The converted functions that nothing in sight calls, names or registers: scripts, or code without a use."""
    out_of_sight: dict[str, str]
    """
    The functions that stay sync, use a session that they are given, and may be given an async one by code that is not
    in sight, each with the place that gives one away: the end of a sentence for ``CV021``.
    """
    passed_on: dict[str, tuple[str, ...]]
    """
    Those of them, and of what they call, that only pass the session on, each with the functions that get it so: these
    have it from there, and no entry of their own.
    """
    given_away: dict[str, str]
    """Those of the others that a decorator gives to such code, each with the place, as the end of a sentence too."""
    right_elsewhere: frozenset[str]
    """
    The functions that stay sync and only give back coroutines of a session, which the calls that find them in a table
    or the like await.
    """
    of_kept: frozenset[libcst.CSTNode] = field(repr=False, compare=False)
    """
    The calls from tables, objects and registries, and the reads of an attribute, that an entry about a function there
    is about: it says that they have to be awaited.
    """
    giving_to_kept: frozenset[str]
    """
    The functions that call what becomes a coroutine from such a place, or give it away with their session, and those
    that give them a session: they have to change with it.
    """
    blocked: tuple[Blocked, ...]
    """What is not awaited although it is a coroutine, in the order of the source."""
    entries: tuple[Entry, ...]
    """The findings made here, in their order."""
    facts: Facts = field(repr=False, compare=False)
    """What the analysis was made from."""
    flow: Flow = field(repr=False, compare=False)
    """What the values of the converted project come from."""

    @cached_property
    def transactions(self) -> Transactions:
        """What becomes of the transactions of the project; to find it, all its code is read, and so once for all."""
        return Transactions(self.flow, self.awaits, self.settles)

    @cached_property
    def listeners(self) -> Listeners:
        """The listeners for the end of a transaction, and which of them something of kwik takes the place of."""
        return Listeners(self)

    @cached_property
    def reach(self) -> Reach:
        """What the event loop runs: the same for whatever blocks it, a call of a library or a sync session."""
        return Reach(self, BlockingCalls(self.facts.symbols, self.facts.graph, self.facts.config))

    @cached_property
    def sync_sessions(self) -> Mapping[libcst.Call, SyncSession]:
        """The calls of async code that make a sync session, or a factory of them that has an async engine."""
        return SyncSessions(self).find()

    @cached_property
    def scoped_sessions(self) -> ScopedSessions:
        """The sessions of SQLAlchemy that each thread has one of, and what is done with them."""
        return ScopedSessions(self)

    @cached_property
    def held_managers(self) -> HeldManagers:
        """The async context managers that no ``with`` enters where they are made, and which of them have an entry."""
        return HeldManagers(self)

    @cached_property
    def patches(self) -> Patches:
        """What the tests put in the place of something else: all their modules are read for it, and so once for all."""
        return Patches(self)

    @cached_property
    def unresolved(self) -> UnresolvedCalls:
        """The calls that may give a coroutine, and that nothing here explains."""
        return UnresolvedCalls(self)

    @cached_property
    def own_apps(self) -> OwnApps:
        """The applications that the tests make for themselves, and what overrides the session of a request there."""
        return OwnApps(self)

    @cached_property
    def reported(self) -> frozenset[CallSite]:
        """The places of ``blocked``, for whoever would say something of them too."""
        return frozenset(item.site for item in self.blocked)

    def awaits(self, call: Site[libcst.Call]) -> bool:
        """Tell whether the conversion puts an ``await`` before a call."""
        return _at(self.facts, call) in self.await_sites

    def settles(self, call: Site[libcst.Call]) -> bool:
        """Tell whether the conversion awaits a call, or reports it, also as one of a method that is not there."""
        site, symbols = _at(self.facts, call), self.facts.symbols
        if site in self.await_sites or site in self.reported:
            return True
        found = resolve_call(
            call.node, module=call.module, function=call.owner, symbols=symbols, manifest=symbols.manifest
        )
        return isinstance(found, Resolved) and found.kind == "session_unknown"

    def stays(self, owner: FunctionInfo | ClassInfo | None, module: str) -> bool:
        """Tell whether some code keeps the sync objects it has: it is of the sync side, or left as a whole."""
        facts, name = self.facts, module if owner is None else owner.name
        is_kept = not isinstance(owner, FunctionInfo) and facts.config.matches_keep_sync(name)
        is_left = name in facts.in_task or name in facts.in_left_test
        return is_kept or is_left or name in facts.pinned or name in facts.excluded

    def can_await(self, owner: FunctionInfo | ClassInfo | None) -> bool:
        """Tell whether code is in a coroutine once the project is converted, or in the body of a split task."""
        if not isinstance(owner, FunctionInfo):
            return False
        return owner.is_async or owner.name in self.to_async or owner.name in self.facts.split_tasks

    def is_in_left_task(self, name: str) -> bool:
        """Tell whether a function is a task of Celery that is left as it is, or in one: the task has its entry."""
        task = self.tasks.get(self.facts.in_task.get(name, ""))
        return task is not None and task.state == "reported"

    def is_in_left_test(self, name: str) -> bool:
        """Tell whether a function is a test that is left as it is because of sync code, or in one: it has its entry."""
        return self.facts.in_left_test.get(name) in self.sync_tests

    def is_async(self, node: libcst.BaseExpression, needs: AbstractSet[CallSite], scope: Scope) -> bool:
        """Tell whether an object that may become async, once the factories in ``needs`` are rewritten, does so."""
        if needs:
            return needs <= self.factory_sites.keys() | self.maker_calls.keys()
        type_, symbols = self.facts.symbols.type_of(node, scope) or "", self.facts.symbols
        is_declared = any(symbols.is_subclass(type_, cls) for cls in names.ASYNC_CLASSES.values())
        return is_declared or scope.name in self.in_event_loop

    def is_async_value(self, node: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether an object is async once the project is converted, also in code that stays sync."""
        value = self.facts.symbols.origins.value(node, scope)
        return value.state == State.ASYNC and self.is_async(node, self.facts.uses.sites_of(value), scope)

    def is_async_factory(
        self, node: libcst.BaseExpression, owner: FunctionInfo | ClassInfo | None, scope: Scope
    ) -> bool:
        """Tell whether an object is a session factory that is async, in code that does not keep its sync objects."""
        is_factory = self.facts.symbols.origins.value(node, scope).kind == names.SESSIONMAKER
        return is_factory and not self.stays(owner, scope.module) and self.is_async_value(node, scope)

    def async_method(self, call: libcst.Call, owner: FunctionInfo | ClassInfo | None, scope: Scope) -> Resolved | None:
        """Return the method that is called when it is one of an async session, engine or connection."""
        facts, func = self.facts, call.func
        is_method = isinstance(func, libcst.Attribute) and not facts.graph.code.is_bound(func)
        if not is_method or self.stays(owner, scope.module):
            return None
        found = resolve_call(call, module=scope.module, function=owner, symbols=facts.symbols, manifest=facts.manifest)
        if not isinstance(found, Resolved) or found.owner is None:
            return None
        needs = {CallSite(item.module, *astuple(item.span)) for item in found.conditions}
        return found if self.is_async(func.value, needs, scope) else None

    def async_class(
        self, node: libcst.BaseExpression, owner: FunctionInfo | ClassInfo | None, scope: Scope
    ) -> str | None:
        """Return which of these three classes an object is of, by the rules for a call of a method they all have."""
        found = self.async_method(libcst.Call(libcst.Attribute(node, libcst.Name(BEGIN))), owner, scope)
        return None if found is None else found.owner


WITHOUT_FIXTURES = FixtureCalls()


def analyse(
    symbols: SymbolIndex,
    roots: Roots,
    config: Config,
    manifest: Manifest,
    fixtures: FixtureCalls = WITHOUT_FIXTURES,
) -> Analysis:
    """
    Decide what the conversion of a project changes; ``fixtures`` has what only the graph of the fixtures shows.

    That is ``facts.fixtures`` in the result, without what the tests do that are left as they are. With more calls in
    it, another analysis converts everything that this one does, but for what only a test led to that is left then.
    """
    facts = Facts(symbols, roots, config, manifest, fixtures)
    while True:
        outcome = _Outcome(facts, solve(facts, with_pins=True), solve(facts, with_pins=False))
        if more := outcome.following():
            facts.following |= more
            continue
        if left := outcome.find_left():
            given = replace(facts.fixtures, left={**facts.left, **left})
            kept = {"left_tasks": facts.left_tasks, "without_loop": facts.without_loop}
            facts = Facts(symbols, roots, config, manifest, given, **kept)
            continue
        if not (tables := outcome.find_with_tables()) <= facts.with_tables:
            facts.with_tables |= tables
            continue
        outcome.place_shared()
        outcome.place_factories()
        outcome.place_kept_factories()
        outcome.place_commands()
        outcome.place_calls()
        # What only says that something not in sight calls a function says nothing of what becomes of the session there.
        known = {
            key
            for key, (item, _) in outcome.blocked.items()
            if item.code != "CV011" and item.reason != findings.IN_TABLE
        }
        tasks = tasks_to_leave(facts, outcome.converted, known)
        without_loop = loops_to_take_out(facts, outcome.loops.keys())
        if not tasks and not without_loop:
            break
        facts = facts.again(fixtures, left_tasks=tasks, without_loop=without_loop)
    outcome.place_listeners()
    outcome.place_untyped()
    outcome.place_ends()
    outcome.place_sync_tests_of_factories()
    outcome.place_left()
    outcome.place_lost_tests()
    outcome.place_entry_points()
    outcome.place_parameters()
    annotations = outcome.annotations()
    outcome.place_models(annotations)
    outcome.place_handlers(annotations)
    outcome.place_read_by_name()
    checked, questions = class_checks(facts.symbols, facts.graph.code, annotations)
    found = Analysis(
        to_async=outcome.converted,
        forced=facts.forced,
        await_sites=_in_order(outcome.awaited),
        enter_sites=_in_order(outcome.entered),
        run_sites=_in_order(outcome.run),
        loop_sites=_in_order(outcome.loops),
        offload_sites=_in_order(outcome.offloaded),
        table_sites=_in_order(outcome.tables),
        factory_sites=outcome.factories(of_maker=False),
        maker_calls=outcome.factories(of_maker=True),
        listener_targets=_in_order(outcome.listened),
        missing=outcome.missing,
        passed_factories=frozenset(),
        split_needed=dict(sorted(outcome.split.items())),
        sync_tests={},
        retyped_functions=annotations.functions(),
        retyped_attributes=annotations.attributes(),
        retyped_elsewhere=tuple(sorted((*retyped_elsewhere(facts.symbols, facts.graph, annotations), *checked))),
        class_questions=questions,
        sync_only=facts.sync_only,
        pinned=dict(sorted(facts.pinned.items())),
        in_event_loop=outcome.final.running - facts.pinned.keys() - facts.in_left_test.keys(),
        in_async_code=outcome.final.inside,
        excluded=facts.excluded,
        tasks=facts.tasks,
        stores=facts.stores,
        uncalled=outcome.uncalled(),
        out_of_sight=(out_of_sight := outcome.out_of_sight()),
        passed_on=outcome.passed_on(out_of_sight),
        given_away=outcome.given_away(out_of_sight),
        right_elsewhere=outcome.right_elsewhere,
        of_kept=frozenset(outcome.of_kept),
        giving_to_kept=outcome.giving_to_kept(),
        blocked=(),
        entries=(),
        facts=facts,
        flow=outcome.flow,
    )
    outcome.leave_replaced(found)
    blocked, entries = outcome.findings()
    passed = outcome.passed_factories
    return replace(found, sync_tests=outcome.sync_tests(), passed_factories=passed, blocked=blocked, entries=entries)


def _in_order(sites: Mapping[CallSite, str]) -> dict[CallSite, str]:
    return dict(sorted(sites.items()))


ASYNC_ALREADY = frozenset(names.ASYNC_CLASSES.values())
MAKE_ASYNC = names.ASYNC_MAKERS | frozenset(names.ASYNC_FACTORIES.values())
"""What makes an async object of another one."""
OF_VALUES = frozenset({"lambda", "table", "value"})
"""The findings about a function that is no call: by the place that names it."""
KEEPS_THREAD = frozenset({findings.AT_THE_SAME_TIME, findings.IN_OTHER_ORDER})
"""Why a thread stays although an ``await`` of a call of its function could take its place."""
DROPS = frozenset({"called", "threaded"})
"""What is done with a function whose coroutine nothing awaits there."""
OF_TESTS = frozenset({"external", "sync"})
"""Why a test stays sync, when it can be corrected there."""
NAMES_OF_GIVEN = ("conn", "session", "db")
"""How the name of what an event handler is given begins, when it is a session or a connection."""
Key = tuple[str, object]


class _Outcome:
    """Decides, for one conversion, what becomes of every use, factory and reference."""

    def __init__(self, facts: Facts, final: Solution, unpinned: Solution) -> None:  # noqa: PLR0915
        self.facts = facts
        self.final = final
        self.converted = final.converted
        self.coroutines = final.converted | facts.already
        """
        The functions that a conversion makes coroutines, this one or one before it.

        Whether what gets one of them awaits it is asked for all alike, so a second run says again what is left.
        """
        self.wanted = unpinned.converted - final.converted
        """What the sync side keeps from being converted, directly or through its callees."""
        self.awaited: dict[CallSite, str] = {}
        self.entered: dict[CallSite, str] = {}
        self.run: dict[CallSite, str] = {}
        self.loops: dict[CallSite, str] = {}
        self.offloaded: dict[CallSite, str] = {}
        self.listened: dict[CallSite, str] = {}
        self.missing: dict[libcst.CSTNode, Resolved] = {}
        self.always: set[tuple[str, str]] = set()
        """The parameters, each with its function, that a listener is put on and every call gives an async object."""
        self.tables: dict[CallSite, str] = {}
        self.fates = Coroutines(facts, final.converted)
        """What becomes of the coroutines that code does not await in their place."""
        self.blocked: dict[tuple[CallSite, str], tuple[Blocked, Key]] = {}
        """With each, what stands for its finding: all that have the same key are covered by one entry."""
        self.covered: set[CallSite] = set()
        """The calls that are awaited, entered or run, or have a finding, before it is asked what tables keep."""
        self.passed_factories: frozenset[CallSite] = frozenset()
        self.of_kept: set[libcst.CSTNode] = set()
        self.raised: set[libcst.BaseExpression] = set()
        """The names that put a function in a table from which a test gives it to ``pytest.raises``."""
        self.called_there: set[tuple[str, str]] = set()
        """The parameters, each with its function, that get a function which has a finding where it is given."""
        self.in_wrappers: set[tuple[str, str]] = set()
        """The functions that a wrapper calls without awaiting them, each with the wrapper."""
        self.given_inside: list[tuple[CallEdge, CallSite, AbstractSet[CallSite], str]] = []
        """The calls in functions that await which give a sync session, with its factories and what gives it."""
        self.causes: dict[CallSite, tuple[Blocked, Key]] = {}
        """The factories that stay sync, with their findings."""
        self.finalizers = {
            arg.value: site for site in facts.graph.code.calls if is_finalizer(site.node.func) for arg in site.node.args
        }
        """What the tests give to ``request.addfinalizer``, each with the call."""
        self.listening: set[tuple[CallSite, str]] = set()
        """The functions of the application that tests make listeners, each with its place."""
        self.flow = Flow(facts.symbols, facts.graph, self.converted)
        self._managers_entered: dict[libcst.BaseExpression, bool] = {}
        self.commands = find_commands(facts)
        """The functions that a library calls as a command, each with that: they have one finding, whoever names it."""
        self.managers = self._find_managers()
        self.async_labels = self._async_labels()
        self.split = self._find_split()
        self.demanded, needed = self._find_demanded()
        self.rewritten = self._find_rewritten(needed)
        self.giving: dict[str, Arrival] = {}
        """The fixtures that themselves give their session to code that stays sync."""
        self.stale: set[CallSite] = set()
        """The factories that stay sync, and that a caller gives an engine or session which becomes async."""
        self.reader: UntypedReader
        """What followed the calls for ``stale``, with its notes on event handlers."""
        self._rewrite_stale()
        self.hidden = HiddenNames(facts.symbols)
        self.unseen = OutOfSight(facts, self.rewritten, self._runs_async)
        self.sharing = {
            name: min(places, key=lambda place: place.site)
            for name, found in facts.shares.items()
            if (places := [place for place in found if place.factories & self.rewritten])
        }
        """The code on the sync side that uses what a module makes and becomes async, with the first place."""

    # -- which side --------------------------------------------------------------------------------------------

    def _awaits(self, owner: FunctionInfo | ClassInfo | None) -> bool:
        """Tell whether the body of a function may have an ``await`` once the project is converted."""
        facts = self.facts
        if not isinstance(owner, FunctionInfo) or owner.name in facts.kept or owner.name in facts.in_task:
            return False
        return owner.is_async or owner.name in self.converted or owner.name in self.facts.split_tasks

    def _has_async_session(self, owner: FunctionInfo | ClassInfo | None) -> bool:
        """
        Tell whether a session that a function is given is an async one.

        One that cannot await is not split: when both sides reach it, it is reported for the async one.
        """
        if not isinstance(owner, FunctionInfo) or owner.name not in self.final.running:
            return False
        is_shared = owner.name in self.facts.sync_only and owner.name in self.async_labels
        return is_shared or owner.name not in self.facts.pinned

    def _is_given_async(self, use: Use) -> bool:
        """Tell whether a session is async that no factory in sight makes, nor the callers of a pinned function give."""
        return self._has_async_session(use.code.owner) and use.takes.isdisjoint(self.facts.pinned)

    def _runs_async(self, owner: FunctionInfo | ClassInfo | None) -> bool:
        """Tell whether a function runs in the event loop, with async sessions, whether or not it awaits."""
        return self._awaits(owner) or self._has_async_session(owner)

    def _async_labels(self) -> dict[str, str]:
        """
        Return the functions that async code leads to, each with the nearest root, without what only tests lead to.

        A converted function that no root leads to stands for itself.
        """
        facts = self.facts

        def is_start(name: str) -> bool:
            # One that is only known to be ``async def`` runs with the sync session that a pinned function gives it.
            is_pinned = name in facts.asynchronous and name in facts.pinned
            is_sync = is_pinned and facts.roots.async_reasons.get(name, ()) == (ALREADY_ASYNC,)
            return facts.symbols.functions[name].module not in facts.test_modules and not is_sync

        def labels(starts: Iterable[str]) -> dict[str, str]:
            named = {name: name for name in starts if is_start(name)}
            return nearest(named, leads, without=facts.apart)

        leads = facts.leads_to
        stuck = {
            node
            for node, parts in facts.uses.both.items()
            if all(part.kind == "sync" or part.needs & self.final.failed for part in parts)
        }
        if stuck:  # what they pass stays sync altogether
            leads = facts.calls_that(lambda edge: facts.in_loop(edge) and edge.node not in stuck, with_idle=False)
        others = labels(self.converted)
        return others | labels((*facts.loop_starts, *facts.forced))

    def _find_split(self) -> dict[str, tuple[str, str]]:
        """Return the functions that both sides need, each with its root on either side."""
        facts = self.facts
        # What SQLAlchemy calls with the sync session has no other root for that.
        called = facts.with_sync_session & self.async_labels.keys()
        found = {name: (self.async_labels[name], name) for name in called if facts.leads_to_given_session(name)}
        # What may be a sync session is no reason to convert a function, but the async side has an async one there too.
        unsure = {
            use.holder
            for use in facts.uses.uses
            if (use.is_mixed or use.is_untold) and use.is_of_session and use.place == "body" and not use.needs
            if use.takes.isdisjoint(facts.pinned)
        }
        # Nor is a transaction that code of either side enters with a plain ``with``, or a method that is only named.
        unsure |= {use.holder for use in facts.uses.begun}
        unsure |= {use.holder for use, _ in facts.uses.values if use.is_of_session and not use.needs}
        for name in self.wanted | unsure:
            stay = self.final.stays.get(name)
            if stay is not None and stay.kind == "sync" and name not in facts.kept and name in self.async_labels:
                found[name] = (self.async_labels[name], stay.detail)
        callers: dict[str, list[str]] = {}
        for caller, callees in facts.leads_to.items():
            for callee in callees:
                callers.setdefault(callee, []).append(caller)
        for name in sorted((facts.asynchronous & facts.pinned.keys()) | facts.kept.keys()):
            # What is ``async def`` already, or a sync root, is never converted: it may be given either session.
            is_registered = name not in facts.kept and bool(
                set(facts.roots.async_reasons.get(name, ())) - {ALREADY_ASYNC, TEST, FIXTURE}
            )
            others = [self.async_labels[c] for c in callers.get(name, ()) if c != name and c in self.async_labels]
            if facts.is_test_code(name) and not all(map(facts.is_test_code, facts.families.of(name))):
                continue  # a fake in the tests is reported as one
            if facts.uses_given_session(name) and (is_registered or others):
                found[name] = (name if is_registered else min(others), facts.pinned.get(name, name))
        # What the callers of a function give is used in its closures as well.
        for use in facts.uses.uses:
            if use.is_of_session and use.place != "run_sync" and not use.is_done and not use.needs:
                shared = [name for name in use.takes if name in facts.on_both_sides and name in self.async_labels]
                found |= {name: (self.async_labels[name], facts.pinned[name]) for name in shared}
        return found

    # -- factories ---------------------------------------------------------------------------------------------

    def _find_demanded(self) -> tuple[dict[CallSite, str], set[CallSite]]:
        """
        Return the factories whose object async code uses, each with the first function that does.

        The second value has those that can all be rewritten: when one of the factories of a session fails, the session
        stays sync, and the others are not rewritten because of it.
        """
        factories, failed = self.facts.uses.factories, self.final.failed
        found: dict[CallSite, str] = {}
        needed: set[CallSite] = set()

        def stuck_of(sites: AbstractSet[CallSite]) -> AbstractSet[CallSite]:
            """Return those of the factories of an object that fail, with all others when one gets a sync object."""
            stuck = sites & failed  # what else the session is made from is given to the one that fails
            return stuck if stuck.isdisjoint(self.facts.given_sync[False]) else sites

        # The fixtures of kwik use what a fixture in the place of one of them gives.
        symbols, uses = self.facts.symbols, self.facts.uses
        given = [
            (name, uses.sites_of(symbols.origins.result(symbols.raw_functions[symbols.functions[name].scope])))
            for name in sorted(self.facts.fixtures.replacing)
        ]
        for use in self.facts.uses.uses:
            owner = use.code.owner
            if use.is_untold or use.is_mixed or use.place == "run_sync" or not self._runs_async(owner):
                continue
            is_coroutine = use.kind == "kwik" or (
                use.kind == "project" and self.facts.gives_coroutine(use, self.converted)
            )
            sites = use.needs if use.is_of_session else use.passes if is_coroutine else frozenset()
            stuck = stuck_of(sites)
            if use.is_offload and use.is_of_session:
                is_connection = use.target in names.GIVE_CONNECTIONS
                if stuck or is_connection or not self._replaces_thread(use):
                    continue  # a thread uses the sync session as before, or opens the sync connection
            if use.is_called and use.holder not in self.converted:
                continue
            given.append((use.holder, sites))
        for holder, sites in given:
            for site in sites:
                found[site] = min(holder, found.get(site, holder))
            stuck = stuck_of(sites)
            needed |= sites - stuck - {need for site in stuck if site in factories for need in factories[site].needs}
        return found, needed

    def _find_rewritten(self, needed: set[CallSite]) -> frozenset[CallSite]:
        """
        Return the ``needed`` factories with all they depend on, and all that depends on them.

        The calls that make what their callers give them count as rewritten, once anything is.
        """
        found: set[CallSite] = set()
        pending = list(needed)
        while pending:
            site = pending.pop()
            if site not in found and site in self.facts.uses.factories:
                found.add(site)
                pending += self.facts.uses.factories[site].needs
                pending += [other for other in self.facts.dependents.get(site, ()) if other not in self.final.failed]
        return frozenset(found | self.facts.generic if found else found)

    def following(self) -> set[CallSite]:
        """
        Return the calls of session factories in code that stays sync, when they still count as failed.

        A factory that is rewritten, or an async one as it is, gives an async session wherever it is called. What uses
        that is converted, as it would be in the next run.
        """
        facts, factories = self.facts, self.facts.uses.factories
        failed = (factories[site] for site in self.final.failed - facts.following)
        return {one.site for one in failed if one.name == names.SESSIONMAKER and one.needs <= self.rewritten}

    def _rewrite_stale(self) -> None:
        """Add the factories that are given what becomes async by a caller, where that is all their function makes."""
        while True:
            self.reader = self._reader()
            self.reader.read(*self._untyped_starts())
            self.stale = self.reader.stale
            more = {site for site in self.stale if site in self.facts.makers and site not in self.final.failed}
            if not more:
                return
            self.rewritten = self._find_rewritten({*self.rewritten, *more})

    def factories(self, *, of_maker: bool) -> dict[CallSite, str]:
        """Return the rewritten factories, or the calls of a session factory, which only its own rewrite changes."""
        found = {site: self.facts.uses.factories[site].name for site in sorted(self.rewritten)}
        return {site: name for site, name in found.items() if (name == names.SESSIONMAKER) == of_maker}

    def place_shared(self) -> None:
        """Record the code of the sync side that shares an engine or a session factory with async code."""
        facts = self.facts
        for name, place in self.sharing.items():
            info = facts.symbols.functions.get(name)
            code, _, key = self._finding(info, name, None, module=place.site.module)
            self._record(Blocked(place.site, place.name, name, code, findings.SHARED), key)

    def place_factories(self) -> None:
        """Record the factories that stay sync although async code uses what they make, or what they are given."""
        facts, opened = self.facts, self.reader.made_async - self.facts.generic
        for site, factory in facts.uses.factories.items():
            # Nothing leads to a method that is given away, whose object has the session factory of async code.
            is_opened = site in opened and factory.code.caller not in self.final.running
            if is_opened and self.fates.is_only_given_back(factory.code.node, factory.code.module, factory.code.caller):
                # It has nothing to await; what gets the session has to enter it, and cannot where it stays sync.
                is_opened = self._is_used_in_sync(factory.code.caller)
            if (site not in self.final.failed and not is_opened) or factory.needs & self.final.failed:
                continue  # it is as it has to be, or only fails with one that is reported
            is_cause = site in self.demanded
            if is_cause and site in facts.failing and factory.code.caller not in self.managers:
                self._block_shared(factory, facts.failing[site])
            elif is_cause:
                user = self.demanded[site]
                is_own, code = user == factory.code.caller, factory.code
                detail = findings.OF_ITS_OWN if is_own else findings.SESSION_FOR.format(user)
                detail = findings.GIVEN_ASYNC if is_own and site in self.stale else detail
                found, _, _ = self._finding(code.owner, code.caller, None, module=code.module)
                # Async code uses it elsewhere: to make the function a coroutine would not help, nor is that needed.
                is_free = not is_own and found == "CV022" and code.caller not in facts.pinned
                fix = findings.made_at_once(factory.name) if is_free else None
                self._block(code, factory.name, site, detail=detail, fix=fix)
            elif factory.is_stale:
                self._block(factory.code, factory.name, site, detail=findings.GIVEN_ASYNC_ONE, is_today=True)
            elif (
                not factory.needs.isdisjoint(self.rewritten)
                or (
                    (is_opened or site in self.stale or self._gets_async(factory))
                    and factory.code.caller not in facts.pinned
                )
                or (site in self.stale | self.reader.made_async and factory.code.caller in self._in_own_threads)
            ):  # in a pinned function, what gives it the engine is at fault, but for a thread, which has it from there
                detail = findings.GIVEN_ASYNC if self.rewritten else findings.GIVEN_ASYNC_ONE
                self._block(factory.code, factory.name, site, detail=detail)
        self.causes = {site: item for (site, _), item in self.blocked.items()}

    def _is_used_in_sync(self, opener: str) -> bool:
        """Tell whether code that stays sync uses what a function gives, and does not only give it back in turn."""
        pending, seen = [opener], {opener, *self.final.running}
        while pending:
            opener = pending.pop()
            for edge in self.facts.graph.edges:
                if edge.callee == opener and edge.caller not in seen:
                    if not self.fates.is_only_given_back(edge.node, edge.module, edge.caller):
                        return True
                    seen.add(edge.caller)
                    pending.append(edge.caller)
        return False

    @cached_property
    def _in_own_threads(self) -> AbstractSet[str]:
        """The functions that ``run`` of a subclass of ``threading.Thread`` leads to: ``start`` calls it."""
        starts = dict.fromkeys(filter(self.facts.is_run_of_thread, self.facts.symbols.functions), "")
        return nearest(starts, self.facts.called).keys()

    def place_kept_factories(self) -> None:
        """
        Record the sync objects that async code may take out of where they are kept, when they are not followed there.

        That is a table which an attribute has, an object of which nothing says the class, such as ``app.state``, and
        whatever a function puts one in that it gets.
        """
        facts = self.facts
        left = {site: one for site, one in facts.uses.factories.items() if site not in self.rewritten}
        for kept in kept_values(facts.symbols, facts.graph.code) if left else ():
            made = facts.makes(kept.value.node, kept.value.scope) & left.keys()
            behind = self.flow.behind((kept.value.node, kept.value.scope))
            places = ((node, at.module) for node, at in behind if isinstance(node, libcst.Call))
            sites = {CallSite(at, *astuple(facts.symbols.span_of(at, node))) for node, at in places} & left.keys()
            sites = sites - made if is_followed(kept, facts.symbols) else sites | made
            inner = {need for one in sites for need in left[one].needs}
            for site in sorted(sites - inner) if sites and self._is_read(kept) else ():
                factory = left[site]
                if factory.name in names.ASYNC_FACTORIES:
                    fix = findings.in_its_place("call", factory.name)
                    blocked = Blocked(site, factory.name, factory.code.caller, "CV011", code_of(kept.target), fix=fix)
                    self._record(blocked, ("kept", site))

    def _is_read(self, kept: KeptValue) -> bool:
        """
        Tell whether code in the event loop, or what makes an async object for it, reads what a value is put in.

        The session factory of an application is read by the dependency of kwik that gives a route its session.
        """
        symbols = self.facts.symbols
        if symbols.is_app_session_factory(kept.target, kept.value.scope):
            return True
        code = [(info.node.body, info.scope) for info in symbols.function_of.values() if self._runs_async(info)]
        made = [self.facts.uses.factories[site].code for site in sorted(self.rewritten)]
        return any(reads(kept, node, scope, symbols) for node, scope in [*code, *((m.node, m.scope) for m in made)])

    def place_sync_tests_of_factories(self) -> None:
        """Record the tests that give a factory a sync engine or session, when it becomes an async one."""
        facts, known = self.facts, {site for site, _ in self.blocked}
        for site, calls in facts.given_sync[True].items():
            holder = facts.uses.factories[site].code
            for call in calls if site in self.rewritten and holder.module not in facts.test_modules else ():
                if (place := _at(facts, call)) not in known:
                    known.add(place)
                    blocked = Blocked(place, holder.caller, call.caller, "CV054", findings.MAKES_OF_SYNC)
                    self._record(blocked, self._test_key(call.caller))

    def _gets_async(self, factory: Factory) -> bool:
        """Tell whether a factory is given an engine or session that was async before this run."""
        node, value = factory.code.node, self.facts.symbols.origins.value
        given = [value(arg.value, factory.code.scope) for arg in node.args] if isinstance(node, libcst.Call) else []
        return any(one.state == State.ASYNC and not one.conditions for one in given)

    def _block_shared(self, factory: Factory, label: str) -> None:
        """Record a factory that a sync root keeps sync."""
        user = self.demanded[factory.site]
        reason = findings.SHARED_FACTORY.format(self.async_labels.get(user, user), label)
        if (calls := self.facts.given_sync[False].get(factory.site)) is not None:
            shown, line = findings.shown(calls[0].anchor), _at(self.facts, calls[0]).line
            reason = findings.GIVEN_BOTH.format(shown, label, line, user)
        key = ("factory", factory.site)
        if factory.code.caller in self.split:
            key = self._family_key("CV020", factory.code.caller)
        self._record(Blocked(factory.site, factory.name, factory.code.caller, "CV020", reason), key)

    # -- uses --------------------------------------------------------------------------------------------------

    def place_calls(self, *, with_values: bool = True) -> None:
        """
        Decide for each call and each reference that may lead to a converted function what becomes of it.

        Without ``with_values``, what is only named there is left out: such a finding is about the function, and not
        about the code that names it.
        """
        self.place_raised()
        self.place_uses()
        self.place_edges()
        for given in self.facts.uses.handed:
            is_called = consumer_of(given.reference, self.facts.symbols) is not None
            if is_called and not self.facts.uses.held.are_items_run(given.reference.receiver, given.site.scope):
                continue  # ``sorted`` or a thread calls it, and nothing runs the coroutine
            self._place_given_sync(given.edge, given.site, _at_edge(given.edge))
        self._place_given_inside()
        self.place_sync_engines()
        self.place_loops_elsewhere()
        self.place_wrappers()
        self.place_references(with_values=with_values)
        self.place_passed_on()
        self.place_finalizers()
        if with_values:
            self._place_method_values()
            self.place_plain()
        self.place_fakes()

    def place_uses(self) -> None:
        """Decide for each use whether it is awaited, run by something else, or left and why."""
        # What a function of the sync side gives back, its callers use as a sync one.
        returned = (use for use in self.facts.uses.returned if use.holder in self.facts.kept)
        for one in (*self.facts.uses.uses, *returned):
            is_shown = one.kind == "session" and not one.needs and one.holder in self._shown_by_calls
            use = replace(one, is_today=True) if is_shown else one
            owner = use.code.owner
            if use.is_of_session and self._is_left(use):
                continue
            if use.is_offload:
                self._place_offload(use)
                continue
            if use.is_today and not self._awaits(owner) and self._is_of_manager(use):
                continue
            if self._is_right_as_it_is(use):
                continue
            outer = None if use.needs or not use.is_of_session else min(use.takes & self.split.keys(), default=None)
            if outer is not None:
                reason, key = findings.PINNED.format(self.split[outer][1]), self._family_key("CV020", outer)
                self._record(Blocked(use.site, use.target, use.holder, "CV020", reason, use.within), key)
            elif use.is_of_session and use.holder in self.split and not (use.needs and self._awaits(owner)):
                self._block(use.code, use.target, use.site)
            elif use.is_of_session and use.needs & self.final.failed:
                self._leave(use)
            elif self._gives_coroutine(use) and not self._block_special(use):
                self._place_coroutine(use)

    def _is_right_as_it_is(self, use: Use) -> bool:
        """Tell whether the source awaits what a use gives, or needs no ``await``; what is awaited may be recorded."""
        if use.is_done:
            self._place_done(use)
            return True
        is_of_sync = use.place == "run_sync" and use.is_of_session
        return is_of_sync or (use.is_called and use.holder not in self.converted)

    def _place_done(self, use: Use) -> None:
        """
        Place a call of a function that is converted, and whose result the source awaits, or enters with ``async with``.

        The function gave that something to await or to enter, and gives a coroutine now. What ``async with`` enters is
        awaited first. An ``await`` gives what the call gave before, and not its result, unless the function awaits it.
        """
        facts = self.facts
        if use.kind != "project" or use.target not in self.converted or facts.is_sync_test_call(use):
            return
        if facts.gave_coroutine(use.target):
            return  # that of a wrapper, which is awaited as before
        if use.code.node in facts.uses.entered:
            self._place_coroutine(use)
        elif not facts.gives_the_same(use.target, self.converted) and not facts.uses.held.is_awaited_again(use.code):
            fix = findings.AWAIT_AGAIN.format(use.target.rpartition(".")[2])
            item = Blocked(use.site, use.target, use.holder, "CV011", findings.STILL_AWAITED, fix=fix)
            self._record(item, ("again", use.site))

    def _place_offload(self, use: Use) -> None:
        """
        Replace a call that runs a coroutine in a thread, or record it.

        A session that stays sync is used in the thread as before.
        """
        if not self._gives_coroutine(use):
            return
        is_run = use.is_done or use.runner is not None
        if self._replaces_thread(use):
            self.offloaded[use.site] = use.target
        elif is_run or isinstance(use.code.node, libcst.Call):
            self._block_thread(cast("Site[libcst.Call]", use.code), use.target, use.site)
        else:  # nothing awaits what an executor runs
            self._block(use.code, use.target, use.site, detail=findings.IN_THREAD)

    def _replaces_thread(self, use: Use) -> bool:
        """Tell whether the coroutine can take the place of its thread: the code awaits or runs what the call gives."""
        is_run = use.is_done or use.runner is not None
        return is_run and self._why_threaded(cast("Site[libcst.Call]", use.code)) is None

    def _why_threaded(self, code: Site[libcst.Call]) -> str | None:
        """Return why a call that runs a coroutine in a thread stays as it is, None when the coroutine replaces it."""
        facts, call = self.facts, code.node
        if self._keeps_offloads(code.caller):
            return findings.IN_THREAD
        if not keeps_order(call, lambda node: facts.symbols.resolve(node, code.scope)):
            return findings.IN_OTHER_ORDER
        around = facts.graph.code.receivers.get(call)
        is_only = around is not None and facts.symbols.resolve(around.func, code.scope) in names.WAIT_FOR_ONE
        is_at_once = not {call, around if is_only else None}.isdisjoint(facts.graph.code.awaited)
        return None if is_at_once or not facts.uses.shares_session(call, code.scope) else findings.AT_THE_SAME_TIME

    def _block_thread(self, code: Site[libcst.Call], target: str, site: CallSite) -> None:
        """Record a call that runs a coroutine in a thread, which stays as it is."""
        why = self._why_threaded(code) or findings.IN_THREAD
        found, _, _ = self._finding(code.owner, code.caller, None, module=code.module)
        if why == findings.AT_THE_SAME_TIME and found in {"CV022", "CV030"}:
            blocked = Blocked(site, target, code.caller, "CV030", why, fix=findings.ONE_BY_ONE)
            self._record(blocked, ("", code.caller))
        else:
            fix = findings.WITHOUT_THREAD if why == findings.IN_OTHER_ORDER else None
            self._block(code, target, site, detail=why, fix=fix)

    def _keeps_offloads(self, holder: str) -> bool:
        """Tell whether the source of a function is left as it is, with what it runs in threads."""
        return holder in self.facts.kept or holder in self.facts.in_task or holder in self.facts.excluded

    def _is_left(self, use: Use) -> bool:
        """Tell whether a use is in a test that is left: what it does with the session is right with the sync one."""
        return self.facts.left_with(use.holder) in self.facts.left

    def _is_of_manager(self, use: Use) -> bool:
        """
        Tell whether a plain ``with`` enters an async context manager of the project, or its body has what is used.

        ``report_calls`` names each such ``with``, however the context manager gets there, and what to do about it.
        """
        if use.form == "enter":
            return self._enters_manager(use.code.node, use.code.scope)
        if not any(self._enters_manager(node, scope) for node, scope in self._entered_for(use.code)):
            return False
        self._record(Blocked(use.site, use.target, use.holder, None, findings.IN_PLAIN_WITH), ("", use.holder))
        return True

    def _enters_manager(self, node: libcst.BaseExpression, scope: Scope) -> bool:
        if node not in self._managers_entered:
            is_plain = node not in self.facts.graph.code.awaited
            kinds = {kind for kind, _ in self.flow.managers(node, scope)} if is_plain else set()
            self._managers_entered[node] = "async" in kinds
        return self._managers_entered[node]

    @cached_property
    def _shown_by_calls(self) -> AbstractSet[str]:
        """
        The plain functions with a parameter that names an async class, when code in sight gives something async there.

        Nothing else shows that they run. Somebody has annotated them, as an entry said: what they await is async. So
        is the session that a method makes, given away as a function, with the async factory of its object.
        """
        facts, is_async = self.facts, self.facts.symbols.origins.is_async_class
        given = {edge.callee: "" for edge in facts.graph.edges if edge.node in facts.uses.gives_async}
        others = self.final.running | facts.asynchronous | facts.pinned.keys() | facts.apart
        shown = {
            name
            for name in nearest(given, facts.called).keys() - others
            if any(is_async(parameter.type) for parameter in facts.symbols.functions[name].parameters)
        }
        return shown | (self.reader.opening - others)

    def _block_special(self, use: Use) -> bool:
        """Record what an ``await`` would not make right wherever it is, and tell whether ``use`` is of that kind."""
        facts = self.facts
        if self._runs_through_connection(use) and self._awaits(use.code.owner):
            self.tables[use.site] = use.target
        elif use.kind == "started":
            self._place_started(use)
        elif use.kind in {"consumer", "maker"}:
            self._place_need_of(use)
        elif facts.is_sync_test_call(use):
            blocked = Blocked(use.site, use.target, use.holder, "CV054", findings.GIVEN_SYNC)
            self._record(blocked, self._test_key(use.holder))
        elif facts.gives_sync_to_forced(use):
            fix = findings.AWAIT_WITH_ASYNC
            self._block(use.code, use.target, use.site, use=use, detail=findings.GIVEN_SYNC, fix=fix)
        elif use.is_mixed:
            sources = self._sync_sources(use.code)
            self._block(
                use.code, use.target, use.site, use=use, detail=findings.MIXED, fix=findings.SEPARATE, sources=sources
            )
        elif use.is_untold:
            self._place_untold(use)
        elif not self._is_one_method(use):
            reason, fix = self._why_hidden(use.target, use.code.node)
            self._block(use.code, use.target, use.site, use=use, detail=reason, fix=fix)
        elif use.kind == "project" and facts.symbols.functions[use.target].is_generator:
            self._block_iterated(use)
        else:
            return False
        return True

    def _block_iterated(self, use: Use) -> None:
        """Record the call of an async generator; the function has the entry where ``contextmanager`` gets it."""
        func = getattr(use.code.node, "func", None)
        if not isinstance(func, libcst.Call) or not self._makes_manager(func, use.code.scope):
            detail = findings.ITERATED if use.target in self.converted else findings.IS_ITERATED
            self._block(use.code, use.target, use.site, use=use, detail=detail)

    def _place_need_of(self, use: Use) -> None:
        """
        Record the same for a use, but for the call of a loaded module that is known to give a coroutine.

        What calls the function around it awaits that, or the call has a ``CV010``.
        """
        code = use.code
        is_awaited = use.may_be is not None and self.fates.is_used(code.node, code.module, code.caller)
        if not is_awaited and not any(map(self._is_coroutine, use.may_be or ())):
            why = findings.NEEDS_SYNC if use.may_be is None else findings.LOADED.format(use.gets)
            self._place_need(code, use.site, use.target, use.kind, reason=why, is_today=use.is_today, fix=use.fix)

    def _place_need(  # noqa: PLR0913
        self,
        code: Site[libcst.CSTNode],
        site: CallSite,
        target: str,
        kind: str,
        *,
        reason: str = findings.NEEDS_SYNC,
        is_today: bool = False,
        fix: str | None = None,
    ) -> None:
        """Record what needs a sync object, for a ``reason``, and gets an async one: already with ``is_today``."""
        if kind == "consumer" and self._handler_of(code.caller) is not None:
            self._place_in_handler(site, target, code.caller)  # it cannot await ``run_sync``
            return
        # An ``await`` would not help, so it does not matter whether one can stand there.
        found, other, key = self._finding(code.owner, code.caller, None, module=code.module, is_today=is_today)
        if found in {"CV022", "CV030"}:
            found, other, key = "CV030", reason, ("", code.caller)
        fix = fix or (findings.GIVE_SYNC if kind == "consumer" else findings.MAKE_ASYNC)
        if is_today and code.caller in self.facts.on_kept_side:
            fix = findings.OWN_SYNC
        self._record(Blocked(site, target, code.caller, found, other, fix=fix), key)

    def _is_one_method(self, use: Use) -> bool:
        """Tell whether each method that a call may run, for the classes its object may be of, is a coroutine."""
        return all(map(self._is_coroutine, self.facts.graph.several.get(use.code.node, ())))

    def _place_started(self, use: Use) -> None:
        """Record a connection that is started already where ``with`` enters it."""
        code, reason, key = self._finding(use.code.owner, use.holder, use, module=use.code.module)
        if code == "CV022" and self._awaits(use.code.owner):
            reason, key = findings.STARTED, ("started", use.site)
        self._record(Blocked(use.site, use.target, use.holder, code, reason, use.within, fix=use.fix), key)

    def _place_untold(self, use: Use) -> None:
        """Record what is wrong when the object is a session, and may be right when it is another one."""
        if use.form == "await":
            is_engine = use.target in names.ONLY_OF_ENGINES
            detail = findings.UNTOLD_ENGINE if is_engine else findings.UNTOLD
            fix = findings.ANNOTATE_ENGINE if is_engine else findings.ANNOTATE
            self._block(use.code, use.target, use.site, use=use, detail=detail, fix=fix)
        elif self._finding(use.code.owner, use.holder, use, module=use.code.module)[0] == "CV022":
            reason, fix = findings.UNTOLD_WITH, findings.WRITE_IF
            self._record(Blocked(use.site, use.target, use.holder, "CV022", reason, fix=fix), ("with", use.site))
        else:  # what the block does with the session cannot be awaited there, whatever gives it
            self._block(use.code, use.target, use.site, use=use)

    def _runs_through_connection(self, use: Use) -> bool:
        """Tell whether ``run_sync`` of a connection can run a call that needs a sync engine or connection."""
        return use.kind == "consumer" and use.place == "body" and use.code.node in self.facts.fixtures.tables

    def find_with_tables(self) -> frozenset[str]:
        """Return the functions that create or drop tables on what becomes async, and that may await it."""
        stays, others = self.final.stays, self.facts.asynchronous
        uses = [
            use for use in self.facts.uses.uses if self._runs_through_connection(use) and self._gives_coroutine(use)
        ]
        return frozenset(use.holder for use in uses if use.holder not in stays and use.holder not in others)

    def _place_coroutine(self, use: Use) -> None:
        handling = self.facts.handling(use, self.converted)
        # What calls a lambda may await what it gives, as ``after_commit`` does.
        is_open = use.is_today or self._awaits(use.code.owner) or use.holder not in self.final.stays
        is_given = use.place == "lambda" and self.fates.is_used(use.code.node, use.code.module, use.code.caller)
        if handling == "run" or is_given or (use.place == "lambda" and self._is_for_loop(use)):
            self.run[use.site] = use.target
        elif not self._needs_own(use) and (self._is_given_back_by(use) or (handling == "unknown" and is_open)):
            self._place_lost(use)
        elif use.place == "body" and self._awaits(use.code.owner):
            if use.kind == "loop" and not self._shows_coroutine(cast("Site[libcst.Call]", use.code)):
                reason, fix = findings.NOT_IN_SIGHT, findings.AWAIT_MAIN
                if use.target == KEPT_RUNNER:
                    reason, fix = findings.CLOSED_BY_RUNNER, findings.AWAIT_WITHOUT_RUNNER
                elif use.target in {TO_SYNC, THREADSAFE}:
                    reason = findings.MORE_THAN_THE_CALL
                self._record(Blocked(use.site, use.target, use.holder, "CV022", reason, fix=fix), ("loop", use.site))
                return
            sites = self.loops if use.kind == "loop" else self.awaited if use.form == "await" else self.entered
            sites[use.site] = use.target
        elif use.place != "lambda" or not self._place_in_lambda(use):
            self._block(use.code, use.target, use.site, use=use)

    def _place_in_lambda(self, use: Use) -> bool:
        """Decide for the coroutine that a lambda gives by the function of the project that gets it, if one does."""
        node, facts = use.code.within[-1], self.facts
        is_whole = isinstance(node, libcst.Lambda) and node.body is use.code.node
        given = facts.references.given_lambda(node) if is_whole else None
        is_left = use.holder in {*facts.in_task, *facts.excluded, *facts.split_tasks}
        if given is None or is_left:
            return False
        what, receiver, parameter, call = given
        if what.handling == "called" and parameter is not None:
            self.called_there.add((receiver.name, parameter))
        if what.handling != "awaited" and use.code.module in facts.test_modules:
            return False  # each lambda of a test has an entry of its own
        if what.handling == "awaited":
            self.run[use.site] = use.target
        elif what.handling == "called" and call is not None:
            place = CallSite(receiver.scope.module, *astuple(self._span(receiver, call)))
            reason = findings.GIVEN_LAMBDA.format(what.receiver)
            blocked = Blocked(use.site, use.target, use.holder, "CV022", reason, use.within)
            self._record(blocked, ("lambda", (place, what.receiver)))
        return what.handling == "awaited" or (what.handling == "called" and call is not None)

    def _is_for_loop(self, use: Use) -> bool:
        """Tell whether a lambda gives the coroutine of a call to an event loop, whose call an ``await`` replaces."""
        around, given = use.code.within[-1], []
        for one in self.facts.by_holder[use.holder]:
            if one.kind == "loop" and isinstance(around, libcst.Lambda):
                call = cast("libcst.Call", one.code.node)
                func = getattr(in_its_place(call, call, one.code.scope, self.facts.symbols), "func", None)
                given += parts_of(around.body) if isinstance(func, libcst.Lambda) and func.body is around.body else ()
        return use.code.node in given

    def place_loops_elsewhere(self) -> None:
        """
        Record the event loops of functions that async code finds in a table, an object or a parameter, or by a name.

        No edge leads to such a function, so nothing converts it. What a thread runs is not called there. A runner in a
        variable has no entry, as when the function is called by its name.
        """
        facts, inside = self.facts, self.final.inside
        settled = inside | facts.asynchronous | facts.kept.keys() | facts.in_task.keys() | facts.excluded
        loops = [use for use in facts.uses.uses if use.kind == "loop" and use.holder not in settled]
        loops = [use for use in loops if use.target != KEPT_RUNNER and not self._asks_for_loop(use.code)]
        calls = {
            site.node
            for site in (facts.graph.code.calls if loops else ())
            if site.caller in inside and not any(isinstance(node, libcst.Lambda) for node in site.within)
        }
        callers: dict[str, list[str]] = {}
        for name, callees in facts.leads_directly_to.items() if calls else ():
            for callee in callees:
                callers.setdefault(callee, []).append(name)
        for use in loops if calls else ():
            leading = sorted(nearest({use.holder: ""}, callers).keys() & facts.symbols.functions.keys())
            sites = [site for name in leading for site in self.unseen.calls_of_kept(name, calls)]
            sites += [site for name in leading for site in facts.read_by_name.calls_of(name) if site.node in calls]
            place, caller = min(((_at(facts, site), site.caller) for site in sites), default=(None, ""))
            if place is not None:
                reason = findings.RUN_FROM_THERE.format(caller, place.line)
                fix = findings.AWAIT_AS_ROOT.format(use.holder)
                # The settings have no name for a function in another one.
                if LOCALS in use.holder or not self._shows_coroutine(cast("Site[libcst.Call]", use.code)):
                    fix = findings.AWAIT_BY_HAND.format(use.holder)
                self._record(Blocked(use.site, use.target, use.holder, "CV022", reason, fix=fix), ("loop", use.site))

    def _asks_for_loop(self, code: Site[libcst.BaseExpression]) -> bool:
        """
        Tell whether a function tries to get the event loop that runs, and has another way for when one does.

        It has none when it only catches the error: then it starts its own loop whatever it has found.
        """
        symbols, raw = self.facts.symbols, self.facts.symbols.raw_functions.get(code.scope)
        tried = () if raw is None else matchers.findall(raw.node.body, matchers.Try())
        calls = (call for one in tried for call in matchers.findall(one.body, matchers.Call()))
        if raw is None or all(symbols.resolve(call.func, code.scope) != names.RUNNING_LOOP for call in calls):
            return False
        ways = [*tried, *matchers.findall(raw.node.body, matchers.If() | matchers.IfExp())]
        ends = matchers.Return() | matchers.Raise()
        return any(matchers.findall(one, ends) or code.node in matchers.findall(one, matchers.Call()) for one in ways)

    def _shows_coroutine(self, code: Site[libcst.Call]) -> bool:
        """Tell whether an ``await`` can take the place of a call that runs a coroutine in an event loop of its own."""
        return in_its_place(code.node, code.node, code.scope, self.facts.symbols) is not None

    def _place_lost(self, use: Use | UntypedUse) -> None:
        """Record a coroutine that was one before, where it is not known whether something awaits it."""
        symbols = self.facts.symbols
        fates = [fate for fate in self.facts.fates(use) if fate.kind != "needed"]
        places = [(fate.scope.module, astuple(symbols.span_of(fate.scope.module, fate.node)), fate) for fate in fates]
        reason, fix = findings.GIVEN_BACK, findings.AWAIT_BACK  # when its function does nothing else with it
        if places:
            module, (line, *_), fate = min(places, key=lambda place: (place[2].kind != "lost", *place[:2]))
            where = line if module == use.site.module else f"{line} of `{module}`"
            reason, fix = findings.LOST.format(findings.shortened(fate.node), where), findings.AWAIT_LOST
        self._record(Blocked(use.site, use.target, use.code.caller, "CV011", reason, fix=fix), ("lost", use.site))

    def _gives_coroutine(self, use: Use) -> bool:  # noqa: PLR0911
        """Tell whether what is called or entered is async once the project is converted."""
        if use.kind == "kwik":
            return True
        if use.kind == "project":
            if use.target in self.facts.asynchronous and self.facts.symbols.functions[use.target].is_generator:
                # It was an async one before: code that hands it on may know that.
                return self.fates.is_read_as_sync(use.code.node, use.code.module, use.code.caller)
            return self.facts.gives_coroutine(use, self.converted)
        if use.kind == "loop":
            # In a function that is ``async def`` already, it fails today, but for one that a conversion has left there.
            # A runner is no reason to convert one.
            is_left = use.holder in self.coroutines and not self._shows_coroutine(cast("Site[libcst.Call]", use.code))
            is_new = use.holder in self.final.inside and (use.holder not in self.facts.asynchronous or is_left)
            is_new = is_new and not self._runs_coroutine_functions(use.holder)
            return is_new and (use.target != KEPT_RUNNER or use.holder in self.coroutines)
        if use.is_mixed:
            is_method = use.target not in self.facts.symbols.functions
            is_awaited = is_method or use.target in self.coroutines or self.facts.gives_coroutine(use, self.converted)
            is_async = not use.needs.isdisjoint(self.rewritten) if use.needs else self._is_given_async(use)
            return is_awaited and (is_async or use.is_today)
        if use.is_today and not self._is_given_async(use):
            return use.kind != "session" or self._is_unawaited(use)
        if use.kind in {"consumer", "maker"} and not use.needs and not isinstance(use.code.owner, FunctionInfo):
            return True  # code of a module gets an object from no caller: one that was async before this run
        return use.needs <= self.rewritten if use.needs else self._is_given_async(use) or self._is_of_fixture(use)

    def _is_of_fixture(self, use: Use) -> bool:
        """Tell whether a test that stays sync uses the session of an async fixture: what requests it is not known."""
        facts, node, name = self.facts, use.code.node, use.holder
        if name not in facts.kept or not facts.is_test_code(name):
            return False
        if isinstance(node, libcst.Call) and isinstance(node.func, libcst.Attribute):
            node = node.func.value
        return facts.fixtures.is_async_fixture(node, use.code.scope)

    def _is_unawaited(self, use: Use) -> bool:
        """Tell whether nothing in sight awaits what a method of an async object gives, in code that stays sync."""
        return not self.fates.is_used(use.code.node, use.code.module, use.code.caller)

    def _is_given_back_by(self, use: Use) -> bool:
        """Tell whether a plain function gives a coroutine of an async object to callers of which that is not known."""
        if not (use.is_today and use.is_of_session) or self._awaits(use.code.owner):
            return False
        return self.fates.of(use.code.node, use.code.module, use.code.caller) in {"returned", "unknown"}

    def _needs_own(self, use: Use) -> bool:
        """Tell whether code of the sync side uses an object that is async already: whatever it does is wrong."""
        return use.is_today and use.is_of_session and use.holder in self.facts.on_kept_side

    def _runs_coroutine_functions(self, wrapper: str) -> bool:
        """
        Tell whether a wrapper, as that of a command, is around ``async def`` functions, and none that becomes one.

        Nothing runs it in an event loop then, unless async code calls one of the functions, or may do so: from a table,
        or in a function of the project that gets it.
        """
        facts, inside = self.facts, self.final.inside
        under = set(facts.around.get(wrapper, ()))
        if under.isdisjoint(facts.asynchronous) or not under.isdisjoint(self.converted):
            return False
        named = [reference for reference in facts.graph.references if reference.function in under]
        if any(one.table is not None or facts.references.given_to(one) is not None for one in named):
            return False
        return all(under.isdisjoint(facts.leads_directly_to.get(name, ())) for name in inside if name != wrapper)

    def _passes_async_session(self, code: Site[libcst.Call], callee: str) -> bool:
        """
        Tell whether code outside the event loop gives an async session to a function that is not converted.

        Code in the event loop leads to the function with it, also when the same call passes a sync one: the function
        runs there too then, and is converted or reported itself.
        """
        if self._runs_async(code.owner):
            return False
        # Of a function that only makes something of it, and stays sync, the entry is where it does.
        stale = self.stale if callee in self.facts.reaching else self.stale - self.causes.keys()
        is_stale = any(self.facts.uses.factories[site].code.caller == callee for site in stale)
        if code.node in self.facts.uses.gives_async and callee not in self.facts.asynchronous:
            # A function that names the async class, or none, has the findings of what it does with the object, unless
            # code of the sync side gives it that: it needs one of its own.
            is_broken = code.caller in self.facts.on_kept_side and not self._breaking.isdisjoint(
                nearest({callee: ""}, self.facts.called)
            )
            is_used = callee in self.facts.reaching  # what only keeps it has no finding, but what works with it has
            return is_stale or is_broken or (is_used and self._gives_other(callee, code, State.ASYNC))
        passed = self.facts.uses.passes.get(code.node, frozenset())
        # Code that has a finding for the engine it shares has this call in it as well, whatever the function does.
        is_used = is_stale or callee in self.facts.reaching or code.caller in self.facts.shares
        return is_used and not passed.isdisjoint(self.rewritten)

    @cached_property
    def _breaking(self) -> set[str]:
        """The functions that fail with what code of the sync side gives them, which is of an async class already."""
        facts, reader = self.facts, self._reader()
        givers = {edge.caller for edge in facts.graph.edges if edge.node in facts.uses.gives_async}
        starts = [info.scope for info in facts.symbols.function_of.values() if info.name in givers]
        uses = reader.read([scope for scope in starts if scope.name in facts.on_kept_side])
        fails = {use.code.caller for use in uses if use.missing is None}  # a missing method has its own entry
        return fails | {facts.uses.factories[one].code.caller for one in reader.stale}

    def _leave(self, use: Use) -> None:
        """Record a use of a session that stays sync, when async code would have had an async one."""
        owner = use.code.owner
        if not self._runs_async(owner):
            return
        cause = next((site for site in sorted(use.needs & self.final.failed) if site in self.causes), None)
        if cause is not None and cause != use.site:
            factory, key = self.causes[cause]
            left = replace(factory, site=use.site, target=use.target, holder=use.holder, cause=cause)
            self._record(left, key)

    # -- what is not awaited -----------------------------------------------------------------------------------

    def _record(self, blocked: Blocked, key: Key) -> None:
        holder = blocked.holder
        if self._is_told_as_whole(holder, blocked.site):  # a task that is left has one finding, for all of it
            blocked, key = replace(blocked, code=None), ("", holder)
        elif holder in self.split and key[0] in OF_VALUES:  # each version of it has functions of one kind
            reason = findings.PINNED.format(self.split[holder][1])
            blocked = replace(blocked, code="CV020", reason=reason, fix=None, sources=())
            key = self._family_key("CV020", holder)
        self.blocked.setdefault((blocked.site, blocked.target), (blocked, key))

    def _block(  # noqa: PLR0913
        self,
        code: Site[libcst.CSTNode],
        target: str,
        site: CallSite,
        *,
        use: Use | None = None,
        detail: str = "",
        fix: str | None = None,
        is_today: bool = False,
        sources: tuple[str, ...] = (),
    ) -> None:
        """Record a coroutine that is not awaited; without ``use``, the function around it is what counts."""
        within = None if use is None else use.within
        is_today = is_today or (use is not None and use.is_today)
        found, reason, key = self._finding(code.owner, code.caller, use, module=code.module, is_today=is_today)
        key = self._key_at(site, code.node, found, key)
        if reason == findings.ON_KEPT_SIDE:
            detail, sources = "", ()
        if is_today and found == "CV030" and code.caller in self.facts.on_kept_side:
            fix = findings.OWN_SYNC
        elif fix is None and reason == findings.CALLED_BACK:
            fix = findings.AWAIT_IN_TEST
        elif fix is None and found == "CV030" and reason == WRAPPER:
            fix = findings.AWAIT_IN_WRAPPER
        elif fix is None and found == "CV030" and reason == EVENT_HANDLER and use is not None and use.kind != "kwik":
            detail = findings.OF_HANDLER if use.is_of_session else ""
            fix = findings.USE_GIVEN if use.is_of_session else findings.CALL_SYNC
            fix = self._use_given(code.caller, fix, holder=code.caller)
        elif fix is None and found == "CV022" and detail in {findings.ITERATED, findings.IS_ITERATED}:
            fix = findings.READ_IT
        elif fix is None and found == "CV022" and code.caller in self.facts.pinned:
            fix = self._fix_on_sync_side(code.caller)
        elif fix is None and found == "CV022" and code.caller in self.reader.given_away:
            is_of_object = detail in {findings.GIVEN_ASYNC, findings.GIVEN_ASYNC_ONE}
            is_of_object = is_of_object or code.caller in self.reader.opening
            fix = findings.AWAIT_AS_VALUE.format(code.caller) if is_of_object else None
        if fix is None and (reason == FINALIZER or (use is not None and self.finalizers.keys() & use.code.within)):
            fix = findings.AFTER_YIELD
        blocked = Blocked(site, target, code.caller, found, detail or reason, within=within, fix=fix, sources=sources)
        self._record(blocked, key)

    def _is_told_as_whole(self, holder: str, site: CallSite) -> bool:
        """
        Tell whether a function stays as it is and something else speaks for it, as for all of a task of Celery.

        Where a task hands on the function of a ``Depends``, the finding of the task does not say so, if it has one.
        """
        facts = self.facts
        return holder in facts.excluded or (holder in facts.in_task and site not in self._given_away_at)

    @cached_property
    def _given_away_at(self) -> set[CallSite]:
        """The places where the application hands on the function that a ``Depends`` has."""
        given = self.facts.fixtures.passed_on
        return {_place_of(one) for one in given if one.module not in self.facts.test_modules}

    def _key_at(self, site: CallSite, node: libcst.CSTNode, code: str | None, key: Key) -> Key:
        """
        Return the key of a finding, one of its own where the application calls or hands on what a ``Depends`` has.

        So has a call of what a factory has given, out of a table or an attribute. Another ``CV022`` is one for all
        that a function does, but any of these places may be the only one where a guard no longer runs.
        """
        is_own = code == "CV022" and site.module not in self.facts.test_modules and node in self._taken_out
        return ("guard", site) if is_own else key

    @cached_property
    def _taken_out(self) -> set[libcst.CSTNode]:
        fixtures = self.facts.fixtures
        return {*fixtures.calls, *fixtures.unproven, *(reference.node for reference in fixtures.passed_on)}

    def _fix_on_sync_side(self, function: str) -> str:
        """Return what runs a coroutine in code that stays sync, which depends on what runs the code."""
        if function in self._in_bridge:
            return findings.BRIDGE
        # No other event loop can start where one runs, nor in a thread that works for one.
        return findings.KEEP_VERSION if function in self._below_loop else start_in_code(self.facts)

    @cached_property
    def _in_bridge(self) -> AbstractSet[str]:
        """The functions that ``call_sync`` runs, and what they call."""
        facts = self.facts
        return nearest({name: "" for name, why in facts.sync_only.items() if why == BRIDGED}, facts.called).keys()

    @cached_property
    def _below_loop(self) -> AbstractSet[str]:
        """The functions that async code of the application leads to, also through a thread."""
        facts = self.facts
        starts = {name for name in (*facts.loop_starts, *facts.asynchronous) if not facts.is_test_code(name)}
        return nearest(dict.fromkeys(starts, ""), facts.called).keys()

    def _finding(  # noqa: C901, PLR0911, PLR0912
        self,
        owner: FunctionInfo | ClassInfo | None,
        holder: str,
        use: Use | None,
        *,
        module: str,
        is_today: bool = False,
    ) -> tuple[str | None, str, Key]:
        """
        Return the code, the reason and the key of the finding for a coroutine in the code of ``holder``.

        With ``is_today``, it is one because its session or engine is an async one already.
        """
        facts = self.facts
        is_function = isinstance(owner, FunctionInfo)
        is_test = module in facts.test_modules
        if holder in facts.in_task:
            return None, findings.TASK, ("", holder)
        if is_function and holder in facts.excluded:
            return None, findings.EXCLUDED, ("", holder)
        if use is not None and use.place == "run_sync" and self._is_of_test(module, use.target):
            return "CV054", findings.CALLED_BACK, self._test_key(holder)
        if use is not None and use.place != "body":
            code = "CV034" if use.consumer is not None else "CV030"
            return code, findings.PLACES[use.place], ("", holder)
        around = next((name for name in facts.around.get(holder, ()) if name in self.split), None)
        if around is not None:
            return "CV020", findings.PINNED.format(self.split[around][1]), self._family_key("CV020", around)
        own = own_stay(facts, holder, facts.pinned) if is_function else None
        outside = facts.roots_outside(holder) if own is not None else ()
        if outside and holder in facts.roots.helpers and holder not in self.split and not is_test:
            return "CV031", findings.EXTERNAL, ("external", outside)
        if own is not None and own.kind == "context" and holder not in self.split:
            return "CV030", own.detail, ("", holder)
        if holder in self.split:
            return "CV020", findings.PINNED.format(self.split[holder][1]), self._family_key("CV020", holder)
        stay = own if holder in facts.asynchronous else self.final.stays.get(holder)
        is_main = not is_function and use is not None and is_in_main(use.site, facts.symbols)
        is_sync_test = is_test and not is_main and (not is_function or (stay is not None and stay.kind in OF_TESTS))
        if is_sync_test:
            return "CV054", findings.OF_TEST, self._test_key(holder)
        if holder in self.sharing:
            return "CV020", findings.SHARED, ("own", holder)
        if is_today and holder in facts.on_kept_side:
            return "CV020", findings.ON_KEPT_SIDE, ("own", holder)
        if not is_function:
            return "CV022", findings.OUTSIDE, ("holder", holder)
        if stay is None:
            return "CV022", findings.NOT_CONVERTED, ("holder", holder)
        if stay.kind == "external" or outside:
            return "CV031", findings.EXTERNAL, ("external", (stay.function,) if stay.kind == "external" else outside)
        if own is None:
            reason = findings.FAMILY.format(stay.function, findings.describe(stay))
            return "CV022", reason, self._family_key("CV022", holder)
        reason = findings.KEPT if holder in facts.kept else findings.PINNED.format(own.detail)
        return "CV022", reason, ("holder", holder)

    def _is_of_test(self, module: str, function: str) -> bool:
        """Tell whether code of the tests uses a function of the application."""
        return function in self.facts.symbols.functions and self.facts.is_for_tests(module, function)

    def _family_key(self, code: str, function: str) -> Key:
        """Return the key of the finding for a function whose family stays sync: the reason is reported once for all."""
        return (code, self.facts.families.of(function))

    def _test_key(self, holder: str) -> Key:
        """Return the key of the finding for a test: that of one that is left covers the functions in it."""
        return ("test", self.facts.left_with(holder))

    # -- calls the resolver does not prove, threads and values --------------------------------------------------

    def place_edges(self) -> None:
        """Record the calls of converted functions that go through a thread, or that are not proven."""
        facts = self.facts
        # A call that is proven for one class of its object may run a method of another one.
        proven = {
            use.code.node
            for use in facts.uses.uses
            if use.kind == "project" and (use.code.node not in facts.graph.several or use.target in self.converted)
        }
        settled = facts.graph.code.awaited | proven
        calls = facts.calls_at
        for edge in facts.graph.edges:
            if edge.node not in calls:
                continue
            code = calls[edge.node]
            site = _at_edge(edge)
            is_said = self._place_given_sync(edge, code, site)
            is_direct = edge.kind == "thread" and direct_offload(edge.node, code.scope, facts.symbols) == edge.callee
            if edge.kind == "run_sync" and edge.callee in self.coroutines:
                self._place_callback(site, edge.callee, edge.caller, RUN_SYNC)
            elif edge.callee not in self.converted:
                self._place_given(edge, code, site, is_said=is_said)
                # That a thread does not await a coroutine function is in the report of unresolved calls.
                if is_direct and edge.callee in facts.asynchronous and self._why_threaded(code) in KEEPS_THREAD:
                    self._block_thread(code, edge.callee, site)
            elif edge.kind == "thread":
                gives_it = facts.uses.decorators.give_coroutine(facts.symbols.functions[edge.callee])
                if gives_it and is_direct and self._why_threaded(code) is None:
                    self.offloaded[site] = edge.callee
                else:
                    self._block_thread(code, edge.callee, site)
            elif edge.kind == "unproven" and edge.node not in settled and not self._is_held(edge.node, edge.callee):
                if isinstance(edge.node.func, libcst.Call) and self._makes_manager(edge.node.func, code.scope):
                    continue  # the function is reported where ``contextmanager`` gets it
                detail, fix = self._why_hidden(edge.callee, edge.node)
                fix = facts.fixtures.fix_of_unproven(edge.node, edge.module, facts.test_modules) or fix
                self._block(code, edge.callee, site, detail=detail, fix=fix)

    def _place_given(self, edge: CallEdge, code: Site[libcst.Call], site: CallSite, *, is_said: bool) -> None:
        """Record a call of a function that is not converted, when it gets an async session, or needs one."""
        if edge.kind in {"call", "unproven"} and self._passes_async_session(code, edge.callee):
            is_today = edge.node in self.facts.uses.gives_async
            detail = findings.PASSES_ASYNC_ONE if is_today else findings.PASSES_ASYNC
            self._block(code, edge.callee, site, detail=detail, is_today=is_today)
        elif (
            not is_said
            and edge.callee in self._needing_async
            and edge.node in self.facts.uses.sync_calls
            and self._gives_other(edge.callee, code, State.SYNC)
        ):
            found, fix, key = "CV022", findings.GIVE_ASYNC_ONE, ("value", site)
            if edge.module in self.facts.test_modules:
                fix = findings.fix_test(edge.caller, self.facts.symbols)
                found, key = "CV054", self._test_key(edge.caller)
            self._record(Blocked(site, edge.callee, edge.caller, found, findings.NEEDS_ASYNC, fix=fix), key)

    def _place_given_sync(self, edge: CallEdge, code: Site[libcst.Call], site: CallSite) -> bool:
        """
        Record a call of a coroutine function in code that cannot await, with a sync session.

        That is one whose factory is not rewritten, or one that the callers give to code which nothing async leads to.
        The function awaits what it does with its session from now on. It is ``async def`` already, or something in
        sight runs its coroutine. It may also be given to what calls it, as in ``anyio.run(load, session)``. When the
        call is in a function that awaits, as the ``main`` in a script, what makes the session is at fault. A coroutine
        that the code drops does nothing with the session: the report of unresolved calls has it.

        Tell whether the call has an entry for what it gives, here or there.
        """
        facts, holder = self.facts, code.caller
        is_dropped = edge.callee in facts.asynchronous and self._drops(code)
        is_run = (edge.callee in facts.asynchronous and not is_dropped) or site in self.run
        if not is_run or edge.callee not in facts.reaching or edge.kind not in {"call", "unproven"}:
            return is_dropped and edge.module not in facts.test_modules
        if not self._has_async_session(facts.symbols.functions[edge.callee]):
            return False
        parts = list(facts.passed_as_async(edge))
        passed = frozenset().union(*map(facts.uses.sites_of, parts))
        if self._awaits(code.owner):
            giver = self._giver_to(edge, passed - self.rewritten)
            if giver is not None:
                self.given_inside.append((edge, site, passed, giver))
            return giver is not None
        is_sync = not passed <= self.rewritten or any(part.is_sync for part in parts)
        is_given = is_sync or (holder not in self.final.running and facts.hands_on(edge))
        if is_given:
            self._record_given(edge, site, passed, holder)
        return is_given

    def _drops(self, code: Site[libcst.Call], asked: frozenset[libcst.Call] = frozenset()) -> bool:
        """
        Tell whether nothing runs a coroutine that a call gives: a statement of its own, or one in a property.

        Of a call that ``partial`` makes later, the calls of what it gives tell. An attribute of an object that is not
        known, as ``super().build``, may be any function that an object keeps under that name: then the call itself is
        one of these, and those that are ``asked`` already tell nothing more.
        """
        facts, asked = self.facts, asked | {code.node}
        if later := [one for one in facts.references.tables.calls_of(code.node.func) if one.node not in asked]:
            return all(self._drops(one, asked) for one in later)
        cannot_await = code.caller in facts.sync_only and code.node not in facts.uses.run_by
        return code.node in facts.graph.code.statements or cannot_await

    def _place_given_inside(self) -> None:
        """Record these calls, but in a function that gets the session itself: what gives it that has the entry."""
        getting = {item.target for item, key in self.blocked.values() if key[0] == "gives"}
        inside, self.given_inside = self.given_inside, []
        for edge, site, passed, giver in inside:
            if edge.caller not in getting:
                self._record_given(edge, site, passed, edge.caller if edge.module in self.facts.test_modules else giver)

    def _record_given(self, edge: CallEdge, site: CallSite, passed: AbstractSet[CallSite], holder: str) -> None:
        self.run.pop(site, None)
        if (cause := next((one for one in sorted(passed) if one in self.causes), None)) is not None:
            factory, key = self.causes[cause]
            self._record(replace(factory, site=site, target=edge.callee, holder=holder, cause=cause), key)
        else:
            item = Blocked(site, edge.callee, holder, "CV022", findings.GIVEN_SYNC_ONE, fix=findings.GIVE_ASYNC)
            self._record_giver(item, edge.module)

    def _record_giver(self, item: Blocked, module: str) -> None:
        """Record a call that gives something sync where an async one is needed: its holder has one entry for all."""
        owner = self.facts.symbols.functions.get(item.holder)
        found, _, key = self._finding(owner, item.holder, None, module=module)
        if found is not None and module in self.facts.test_modules:
            item, key = replace(item, code="CV054", fix=None), ("test", item.holder)
        elif found in {None, "CV020"}:
            item = replace(item, code=found, fix=None)
        else:
            key = ("gives", item.holder)
        self._record(item, key)

    def _giver_to(self, edge: CallEdge, made: AbstractSet[CallSite]) -> str | None:
        """
        Return the code that gives a sync session to a call in a function that awaits.

        It makes the session, with the last of the factories in ``made``, or a function that is around the call gets it
        from its callers, and starts an event loop for the one that awaits.
        """
        facts, factories = self.facts, self.facts.uses.factories
        # What a session factory gives is as that is: only a call that makes one tells.
        makers = {site: factories[site] for site in made if factories[site].name != names.SESSIONMAKER}
        if makers:
            last = makers.keys() - {need for one in makers.values() for need in one.needs}
            return makers[min(last or makers)].code.caller  # there is none when each needs another one
        around = [*_around(edge.caller)]
        for outer, inner in pairwise(around):
            if outer not in self.final.running and self._starts(outer, inner) and facts.hands_on(edge, outer):
                return outer
        return None

    def _starts(self, function: str, coroutine: str) -> bool:
        """Tell whether a function starts an event loop for a coroutine function, called or only named there."""
        facts = self.facts
        if function not in facts.starts_loop:
            return False
        calls = [cast("libcst.Call", use.code.node) for use in facts.by_holder[function] if use.kind == "loop"]
        loops = {*calls, *(call.func for call in calls)}
        called = {
            edge.callee for edge in facts.graph.edges if edge.caller == function and edge.node in facts.uses.run_by
        }
        named = {one.function for one in facts.graph.references if one.holder == function and one.receiver in loops}
        return coroutine in called | named

    def place_sync_engines(self) -> None:
        """
        Record the calls that give an engine or session that stays sync to code that says nothing of what it gets.

        That code makes an async session of it, which is the reverse of ``stale``: the factory is rewritten for other
        callers, or because async code uses what it makes. Or it gives it to a function that needs an async one, which
        it may take out of a table or get as a value.
        """
        facts, uses = self.facts, self.facts.uses
        run = facts.graph.code.awaited | uses.run_by.keys()  # what drops the coroutine does nothing with the session
        kept: dict[Site[libcst.Call], list[str]] = {}
        for name in filter(self._needs_async, sorted(facts.asynchronous & facts.reaching)):
            for site in self.unseen.calls_of_kept(name, run):
                kept.setdefault(site, []).append(name)
        left = uses.factories.keys() - self.rewritten - self.causes.keys()
        giving = [
            site
            for site in (*facts.graph.code.calls, *(given.site for given in uses.handed))
            if site.node in uses.sync_calls or not uses.passes.get(site.node, frozenset()).isdisjoint(left)
        ]
        known, own = {site for site, _ in self.blocked}, {site.anchor for site in giving}
        own -= {site.anchor for site in kept}
        stuck = (self.final.running & facts.reaching) - self.converted - facts.asynchronous
        reader = LeftReader(facts.symbols, facts.graph, uses, left, stuck=stuck, kept=kept)
        giving += filter(reader.gives_something, kept)

        def read(passed: Iterable[tuple[RawFunction, Given]]) -> tuple[set[str], set[str]]:
            """Return the functions that make a session, and those that need one, of what these are given."""
            reader.stale, reader.typed = set(), set()
            reader.read((), passed)
            makers = {uses.factories[one].code.caller for one in reader.stale & self.rewritten}
            makers |= {reader.async_today[one] for one in reader.stale & reader.async_today.keys()}
            # What the calls themselves give to a function that says what it gets is looked at with the other edges.
            typed = [(site, name) for site, name in reader.typed if site.anchor not in own]
            typed = [(site, name) for site, name in typed if _at(facts, site) not in known]
            return makers, {name for _, name in typed if self._needs_async(name)}

        coroutines = {edge.node for edge in facts.graph.edges if edge.callee in facts.asynchronous}
        giving = [site for site in giving if site.node not in coroutines or not self._drops(site)]
        # They are read together first, and then each by itself, to tell which it is.
        for site in giving if any(read(passed for one in giving for passed in reader.passed_by(one))) else ():
            makers, needing = read(reader.passed_by(site))
            place = _at(facts, site)
            if (makers or needing) and place not in known:
                self.run.pop(place, None)
                fix = findings.GIVE_ASYNC_ENGINE if makers else findings.GIVE_ASYNC
                reason, target = findings.GIVEN_SYNC_ONE, min(makers or needing)
                self._record_giver(Blocked(place, target, site.caller, "CV022", reason, fix=fix), site.module)

    def _needs_async(self, function: str) -> bool:
        """Tell whether a function awaits something on a session or the like that it is given."""
        info = self.facts.symbols.functions[function]
        return function in self.facts.reaching and self._awaits(info) and self._has_async_session(info)

    @cached_property
    def _needing_async(self) -> AbstractSet[str]:
        """The functions that fail with a sync object where they name an async class: any other works with either."""
        facts = self.facts
        makers = {s.caller for s in facts.graph.code.calls if facts.symbols.resolve(s.node.func, s.scope) in MAKE_ASYNC}
        return facts.asynchronous | makers

    def _gives_other(self, callee: str, code: Site[libcst.Call], state: State) -> bool:
        """Tell whether a call gives a session or the like of a ``state`` to a parameter that names the other class."""
        symbols, is_sync = self.facts.symbols, state == State.SYNC
        for function in symbols.definitions_of(callee):
            given = dict(symbols.origins.passed(function, code.node, code.scope))
            for parameter in symbols.function_of[function.scope].parameters:
                names_async = symbols.origins.is_async_class(parameter.type)
                names_other = names_async if is_sync else parameter.annotation in RETYPED
                if names_other and parameter.name in given and given[parameter.name].state == state:
                    return True
        return False

    def find_left(self) -> dict[str, Arrival]:
        """
        Return the tests, but for those that are known, that give an async session to code that stays sync.

        When other async code gives it one too, that code is reported instead. A fixture is never left, because others
        may need what it gives: one that itself gives its session to such code goes to ``giving``.
        """
        facts, functions = self.facts, self.facts.symbols.functions
        # What a method that a library calls keeps sync in its class has a finding of its own.
        stay = {n for n, root in facts.pinned.items() if n not in self.async_labels and root not in facts.keeping_own}
        reader = SyncCodeReader(facts, self.rewritten, stay)
        leading = nearest({name: name for name in stay}, callers_in(facts.called))
        found: dict[str, Arrival] = {}
        for name in sorted(leading.keys() & functions.keys() - facts.left.keys()):
            is_test = functions[name].pytest_role is not None or facts.kept.get(name) == EXTERNAL_OVERRIDE
            if not is_test or not facts.is_test_code(name):
                continue
            arrival = reader.arrival(facts.symbols.raw_functions[functions[name].scope], leading[name])
            if arrival is not None:
                found[name] = arrival
        self.giving = {name: found.pop(name) for name in sorted(found) if functions[name].pytest_role == "fixture"}
        return found

    def place_left(self) -> None:
        """Record the tests and fixtures that give an async session to code that stays sync."""
        for name, arrival in {**self.facts.left, **self.giving}.items():
            if name in self.facts.left and self._is_right_as_left(name, arrival):
                continue
            info = self.facts.symbols.functions[name]
            given = findings.IS_GIVEN if arrival.is_certain else findings.MAY_GET
            reason = findings.KEPT_SYNC.format(self.facts.pinned[arrival.function], given)
            if arrival.through:
                reason += f" through the fixture{'s' * (len(arrival.through) > 1)} {findings.quoted(arrival.through)}"
            fix = f"{findings.GIVE_SYNC}{self._on_context(name)}" if name in self.giving else ""
            fix = fix or self._sync_fixtures(name, arrival)
            site = CallSite(info.module, *astuple(info.span))
            # A fixture in the place of one of kwik has one entry, which the report of the fixtures makes.
            code = "CV081" if name in self.facts.fixtures.overriding else "CV054"
            self._record(Blocked(site, arrival.function, name, code, reason, fix=fix), ("test", name))

    def place_lost_tests(self) -> None:
        """Record the coroutines that ``unittest`` runs as tests: they do nothing, and no other entry may say so."""
        symbols, told = self.facts.symbols, {key for _, key in self.blocked.values()}
        for name, info in symbols.functions.items():
            if is_lost_in_unittest(info, symbols) and self._test_key(name) not in told:
                site, fix = CallSite(info.module, *astuple(info.span)), findings.WRITE_PLAIN
                self._record(Blocked(site, name, name, "CV054", findings.IN_UNITTEST, fix=fix), ("unittest", name))

    def _is_right_as_left(self, test: str, arrival: Arrival) -> bool:
        """
        Tell whether a test that is left has the sync session that it makes, and nothing else that 2.0 changes.

        In an ``async def`` the factories make an async one, and a context refuses the sync one.
        """
        is_alone = arrival.is_own and not arrival.others and test not in self.facts.asynchronous
        return is_alone and not self._calls_coroutine(arrival.calls) and not self._makes_context(test)

    def _sync_fixtures(self, test: str, arrival: Arrival) -> str:
        """
        Return what to do for a test that is left: which fixtures have to give it a sync session.

        That is only right when nothing else uses the async one, whose connection is another. An engine is shared by
        all connections, and what is seen through it is committed: the sync code gets a sync one in any case, and the
        test may keep a session that others share. So it is with a session that the test makes, unless a coroutine gets
        that one as well.
        """
        facts = self.facts
        engines = [name for name in arrival.through if self._gives_engine(test, name)]
        is_engine = bool(engines) and len(engines) == len(arrival.through)
        is_apart = is_engine or (arrival.is_own and not self._calls_coroutine(arrival.sharing))
        awaits = self._calls_coroutine(arrival.calls)
        # An ``async def`` can await what it does with the others, and needs a fixture for the one that it makes.
        is_shared = awaits or facts.fixtures.shares_session(test) or (arrival.is_own and test in facts.asynchronous)
        others = () if is_apart and is_shared else arrival.others
        awaits = awaits or others != arrival.others
        if (awaits or is_shared) and facts.roots.sync_roots.get(test) == EXTERNAL_OVERRIDE:
            return findings.fix_test(test, facts.symbols)  # no ``await`` helps in it
        if is_shared and not is_apart:
            *steps, last = [*self._sync_steps(test, engines), findings.THROUGH_ASYNC]
        else:
            steps = self._sync_steps(test, (*others, *arrival.through)) or [findings.OWN_FIXTURE.format("sync_session")]
            *steps, last = [*steps, *([findings.AWAIT_COROUTINES] if awaits else [])]
            last += self._on_context(test)
        fix = f"{', '.join(steps)}, and {last}" if steps else last
        return fix if arrival.is_certain else f"{fix}{findings.IF_NONE}"

    def _on_context(self, function: str) -> str:
        """Return what to say of kwik's context, when a test or fixture has one: that one takes no sync session."""
        symbols, info = self.facts.symbols, self.facts.symbols.functions[function]
        given = [symbols.origins.value(libcst.Name(one.name), info.scope).cls for one in info.parameters]
        has_one = any(cls is not None and symbols.is_subclass(cls, names.CONTEXT) for cls in given)
        return findings.NO_CONTEXT if has_one or self._makes_context(function) else ""

    def _makes_context(self, function: str) -> bool:
        """Tell whether a test or fixture makes a context of kwik, itself or in a helper that stays sync."""
        return any(f"{name}.".startswith(f"{function}.") for name in self._with_contexts)

    @cached_property
    def _with_contexts(self) -> frozenset[str]:
        """The functions of the tests that make a context, or call a function there that stays sync and does."""
        facts = self.facts
        makers = [site for site in facts.graph.code.calls if context_session(site, facts.symbols) is not None]
        beyond = {
            name
            for name, info in facts.symbols.functions.items()
            if not facts.is_test_code(name)
            or (info.pytest_role is None and (name in self.converted or name in facts.asynchronous))
        }
        return frozenset(nearest({site.caller: "" for site in makers}, callers_in(facts.called), without=beyond))

    def _calls_coroutine(self, calls: Iterable[str]) -> bool:
        """Tell whether some of what a test that is left calls is a coroutine, one of an earlier run included."""
        return any(name in self.facts.asynchronous or self._becomes_coroutine(name) for name in calls)

    def _sync_steps(self, test: str, requested: Iterable[str]) -> list[str]:
        """Return what a test has to use in the place of the fixtures that it asks for by these names."""
        steps: list[str] = []
        own: dict[str, list[str]] = {}
        for name in requested:
            sync = {names.SYNC_COUNTERPARTS.get((one and one.kwik) or "") for one in self._filling(test, name)}
            if None in sync:
                own.setdefault("sync_engine" if self._gives_engine(test, name) else "sync_session", []).append(name)
            else:
                steps.append(findings.USE_SYNC.format(sync.pop(), name))
        return steps + [
            findings.OWN_FIXTURE.format(sync) + findings.INSTEAD.format(findings.quoted(found))
            for sync, found in own.items()
        ]

    def _filling(self, test: str, name: str) -> Sequence[FixtureAt | None]:
        """Return the fixtures that a test may get as ``name``."""
        symbols = self.facts.symbols
        raw = symbols.raw_functions[symbols.functions[test].scope]
        return symbols.fixtures_filling(raw, name) or [symbols.kwik_fixture_at(name, raw)]

    def _gives_engine(self, test: str, name: str) -> bool:
        """Tell whether what a test gets as ``name`` is an engine: that of kwik, or one that the project gives."""
        origins = self.facts.symbols.origins
        return all(
            one is not None
            and (one.kwik == "engine" or (one.function and origins.result(one.function).kind == names.ENGINE))
            for one in self._filling(test, name)
        )

    def _why_hidden(self, function: str, call: libcst.CSTNode) -> tuple[str, str]:
        """Return why a call that leads to a function does not prove that it gives its coroutine, and what to do."""
        symbols = self.facts.symbols
        others = [f"`{name}`" for name in self.facts.graph.several.get(call, ()) if name != function]
        if others:
            return findings.OF_SEVERAL.format(findings.listed(others)), findings.AWAIT_SEVERAL
        info = symbols.functions[function]
        if info.class_name is not None and symbols.is_protocol(info.class_name):
            return findings.OF_PROTOCOL.format(info.class_name), findings.AWAIT_PROTOCOL
        # Of a decorator that is understood, it is certain what it gives.
        unknown = [f"`{_name_of(site, symbols)}`" for site in self.facts.uses.decorators.of(info).unknown]
        return findings.HIDDEN.format(", ".join(unknown)) if unknown else findings.UNPROVEN, findings.AWAIT_HIDDEN

    def _reader(self, elsewhere: Mapping[libcst.CSTNode, Mapping[str, libcst.Call]] | None = None) -> UntypedReader:
        facts = self.facts
        only_sync = facts.pinned.keys() - facts.on_both_sides
        return UntypedReader(
            facts.symbols,
            facts.graph,
            facts.uses,
            self.rewritten,
            only_sync,
            converted=self.converted,
            reported=self.causes.keys(),
            handlers=self._event_handlers,
            elsewhere=facts.called_elsewhere if elsewhere is None else elsewhere,
            makers=facts.references.tables.made_elsewhere,
        )

    def _untyped_starts(self) -> tuple[list[Scope], list[tuple[RawFunction, Given]]]:
        """
        Return the functions that have async objects, and those that no call in sight gives theirs.

        These are the wrappers, which get the objects of what they are around, and what seeds the database.
        """
        facts = self.facts
        # Code outside the event loop may make a session that becomes async, or is one.
        makers = {
            edge.caller
            for edge in facts.graph.edges
            if (edge.node in facts.uses.gives_async and edge.caller not in facts.on_kept_side)
            or not facts.uses.passes.get(edge.node, frozenset()).isdisjoint(self.rewritten)
        }
        # What shares one with async code is reported, and needs one of its own, as all code of the sync side does.
        makers -= facts.shares.keys()
        # A test that is left gets a sync session in the place of what it gives now.
        infos = [i for i in facts.symbols.function_of.values() if i.name not in facts.in_left_test]
        infos = [i for i in infos if i.name in makers or self._runs_async(i)]
        given = [
            (around.wrapper, given_to_wrapper(around.wrapper, around.calls, info, facts.symbols))
            for info in infos
            if self._runs_async(info)
            for around in facts.uses.decorators.of(info).wrappers
            if around.wrapper is not None
        ]
        seeds = [i for i in infos if SEED in facts.roots.async_reasons.get(i.name, ()) and self._runs_async(i)]
        session = ASYNC.of_kind(names.SESSION)
        given += [
            (facts.symbols.raw_functions[info.scope], tuple((one, session) for one in self._sessions_of_seed(info)))
            for info in seeds
        ]
        given += [
            (facts.symbols.raw_functions[info.scope], ((own[1].name, ASYNC.of_kind(names.SESSION)),))
            for info in facts.symbols.function_of.values()
            if facts.sync_only.get(info.name) == STORE_FACTORY
            if len(own := [one for one in info.parameters if one.name != info.scope.self_name]) > 1
        ]  # kwik calls it with the request, the session and the settings
        return [*self._modules_with_async(), *(info.scope for info in infos)], given

    def _modules_with_async(self) -> list[Scope]:
        """Return the modules whose own code gives a function of the project an object that is or becomes async."""
        facts, scopes = self.facts, self.facts.symbols.module_scopes
        value = facts.symbols.origins.value
        found = {
            edge.caller
            for edge in facts.graph.edges
            if edge.caller in scopes and isinstance(edge.node, libcst.Call) and not edge.within
            if any(value(node, scopes[edge.caller]).state == State.ASYNC for node in given_to(edge.node))
        }
        found = {name for name in found if name not in facts.shares and not facts.config.matches_keep_sync(name)}
        return [scopes[name] for name in sorted(found)]

    def _sessions_of_seed(self, info: FunctionInfo) -> list[str]:
        """
        Return the parameters of a function that kwik may give a session.

        That is the first one that is not filled where kwik is given the function: a ``partial`` there fills others.
        When no such place is in sight, each one that names the function counts.
        """
        symbols, own = self.facts.symbols, [one.name for one in info.parameters if one.kind.startswith("positional")]
        filled: dict[bool, set[int]] = {True: set(), False: set()}
        for reference in self.facts.graph.references:
            if reference.function == info.name:
                call, scope = reference.call, symbols.scope_named(reference.holder, reference.module, reference.span)
                is_partial = call is not None and symbols.resolve(call.func, scope) == names.PARTIAL
                count = sum(arg.keyword is None for arg in call.args) - 1 if call is not None and is_partial else 0
                options = [arg.keyword.value for arg in getattr(reference.receiver, "args", ()) if arg.keyword]
                filled["seed_db" in options].add(count)
        first = int(info.scope.self_name is not None)
        return [name for place in sorted(filled[True] or filled[False] or {0}) for name in own[first + place :][:1]]

    def place_untyped(self) -> None:
        """Record what functions await on an async object that only the calls of async code show them to have."""
        facts, calls = self.facts, {}
        for edge in facts.graph.edges:
            calls.setdefault(edge.callee, set()).add(edge.node in facts.uses.gives_async)
        only_async = {name for name, found in calls.items() if found == {True}}
        reader, (starts, given) = self._reader(), self._untyped_starts()
        # Not all the ``starts``: some only make an async session, and have a sync one of their callers.
        running = {info.scope for info in facts.symbols.function_of.values() if self._runs_async(info)}
        found = reader.read(starts, given)
        certain = {(use.site, use.target) for use in found}
        named = {
            node: own
            for node, own in self.unseen.methods_by_name.items()
            for site in [facts.calls_at[node]]
            # Code that awaits the call means a coroutine, and not the plain method of that name, unless it asks first.
            if not self.fates.is_used(node, site.module, site.caller)
            or self.fates.is_asked_about(node, site.module, site.caller)
        }
        reader_by_name = self._reader({**named, **facts.called_elsewhere})
        more = reader_by_name.read(starts, given) if named else ()
        others = [u for u in more if (u.site, u.target) not in certain and u.need is None and u.listened is None]
        uses = []
        for use in [*found, *others]:
            if use.target == names.OPENS and self._is_opened_later(use.code):
                continue
            if use.listened is not None:
                is_certain = not use.is_mixed and not self._stays(use.code)
                if is_certain and reader.is_always_async(use, running, facts.roots.async_roots):
                    self.listened[self._listened_at(use.code.module, use.listened)] = use.target
                    if isinstance(use.listened, libcst.Name):
                        self.always.add((use.code.caller, use.listened.value))
                else:
                    self._place_listener(use.code, use.target)
                continue
            uses.append(use)
        self._place_untyped_uses(uses, only_async=only_async, by_name=others)
        for reference in sorted({**reader_by_name.named, **reader.named}.values(), key=_place_of):
            if not self._is_looked_at(reference):
                self._place_method_value(reference)
        self._place_made_elsewhere(reader, only_async)

    def _place_made_elsewhere(self, reader: UntypedReader, only_async: AbstractSet[str]) -> None:
        """
        Record the calls that make an async object of a class out of a table, when nothing in that class shows it.

        ``reader`` has followed the calls of async code. A class counts when one of its methods would have to await
        something, and has no entry: that of a direct call of the class tells what to do about all of them. What a
        constructor lacks is said once, where the first of these calls is. When the class says what it gets, what lacks
        an annotation is further on, and has the entry that a direct call leads to.
        """
        facts, inner, told = self.facts, self._reader(), set[str]()
        beyond: dict[tuple[CallSite, str], UntypedUse] = {}
        named: dict[libcst.CSTNode, ValueReference] = {}
        for site, objects in sorted(reader.made.items(), key=lambda made: _at(facts, made[0])):
            constructors = {cls: facts.symbols.find_method(cls, "__init__") or cls for cls in sorted(objects)}
            left = []
            for cls in (cls for cls, constructor in constructors.items() if constructor not in told):
                if self._says_what_it_gets(cls, constructors[cls]):
                    inner.named.clear()
                    uses = inner.read((), self._methods_with(cls, objects[cls]))
                    is_mixed = self._made_with_sync(cls) is not None
                    more = (replace(use, is_mixed=use.is_mixed or is_mixed) for use in uses if self._has_no_entry(use))
                    beyond |= {(use.site, use.target): use for use in more}
                    named |= inner.named
                elif self._lacks_entry(inner, cls, objects[cls]):
                    left.append(cls)
            told |= {constructors[cls] for cls in left}
            for cls in left:
                sync = self._made_with_sync(cls)
                reason = findings.MADE_OF.format("it" if len(left) == 1 else "them")
                sources = () if sync is None else self._sync_sources(sync)
                reason += "" if sync is None else findings.MADE_OF_SYNC.format(sync.caller)
                reason += findings.FROM.format(findings.quoted(sources)) if sources else ""
                fix = findings.ANNOTATE_MADE if sync is None else findings.SEPARATE
                place = _at(facts, site)
                self._record(
                    Blocked(place, cls, site.caller, "CV022", reason, fix=fix, sources=sources), ("makes", place)
                )
        for use in beyond.values():
            # What a direct call leads to may be known by now.
            if use.listened is not None and self._listened_at(use.code.module, use.listened) not in self.listened:
                self._place_listener(use.code, use.target)
        others = [use for use in beyond.values() if use.listened is None]
        self._place_untyped_uses(others, only_async=only_async, by_name=())
        for reference in named.values():
            if (_place_of(reference), reference.function) not in self.blocked and not self._is_looked_at(reference):
                self._place_method_value(reference)

    def _listened_at(self, module: str, node: libcst.BaseExpression) -> CallSite:
        """Return the place of an object that a listener is put on, by which ``listened`` has it."""
        return CallSite(module, *astuple(self.facts.symbols.span_of(module, node)))

    def _made_with_sync(self, cls: str) -> Site[libcst.Call] | None:
        """Return a call that makes an object of a class with a sync session."""
        return next((one for one in self.unseen.made.get(cls, ()) if self._gives_sync(one)), None)

    def _says_what_it_gets(self, cls: str, constructor: str) -> bool:
        """Tell whether a class says that it gets a session or the like: an attribute, or what makes an object of it."""
        symbols, info = self.facts.symbols, self.facts.symbols.functions.get(constructor)
        types = {cls, *(one.type or "" for one in (() if info is None else info.parameters))}
        return not types.isdisjoint({*OWNERS, *CONVERTED_OWNERS}) or any(map(symbols.origins.may_have_session, types))

    def _methods_with(self, cls: str, objects: Iterable[Value]) -> Iterator[tuple[RawFunction, Given]]:
        """Yield the methods of a class with each of these objects; the constructor has what it is given as well."""
        symbols = self.facts.symbols
        for name in symbols.defined_names(cls):
            for function in symbols.definitions_of(symbols.find_method(cls, name) or ""):
                if function.scope.self_name is not None:
                    for one in objects:
                        more = one.given or () if name == "__init__" else ()
                        yield function, ((function.scope.self_name, one), *more)

    def _has_no_entry(self, use: UntypedUse) -> bool:
        """Tell whether nothing awaits a coroutine of an async object, and no entry says so."""
        return (use.site, use.target) not in self.blocked and self._fate_at(use.code) != "used"

    def _lacks_entry(self, reader: UntypedReader, cls: str, objects: Iterable[Value]) -> bool:
        """Tell whether a method would have to await something with one of these objects, and no entry says so."""
        reader.named.clear()
        uses = reader.read((), self._methods_with(cls, objects))
        named = [one for one in reader.named.values() if (_place_of(one), one.function) not in self.blocked]
        return any(map(self._has_no_entry, uses)) or any(self._kept(reference).handling in DROPS for reference in named)

    def _place_untyped_uses(
        self, uses: Iterable[UntypedUse], *, only_async: AbstractSet[str], by_name: Collection[UntypedUse]
    ) -> None:
        """
        Record these uses, but for what is no listener any more.

        The functions ``only_async`` always get something async, and only their names lead to those of ``by_name``.
        """
        facts, kept, gone = self.facts, self._called_elsewhere, self._listeners_of_commits()
        for use in uses:
            if not gone.isdisjoint(use.code.within):
                continue
            if use.need is None and self._handler_of(use.code.caller) is not None:
                self._place_in_handler(use.site, use.target, use.code.caller)
                continue
            if use.missing is not None:
                self.missing[use.code.node] = use.missing
                continue
            if use.need is not None and not use.is_mixed:
                self._place_need(use.code, use.site, use.target, use.need.kind)
                continue
            sites = [facts.calls_at[node] for node, names_ in kept.items() if use.code.caller in names_]
            node, resolve = use.code.node, partial(self.facts.symbols.resolve, scope=use.code.scope)
            is_threaded = isinstance(node, libcst.Call) and run_elsewhere(node, resolve) is not None
            # What a thread gives is the coroutine, and not its result, also when it is awaited.
            fate = "lost" if is_threaded else self._fate_at(use.code)
            if fate == "used":
                continue  # what calls the function knows that it gives back a coroutine
            if use.code.caller.endswith(names.PLAIN_WITH):
                self._block(use.code, use.target, use.site)  # with the entry of its class
                continue
            if fate == "unknown":
                self._place_lost(use)
                continue
            # In a function that cannot await, a type would not help.
            code, _, _ = self._finding(use.code.owner, use.code.caller, None, module=use.code.module)
            # What ``with`` enters and is a session is the call of a factory, and has no variable before that.
            is_made = isinstance(node, libcst.Call) and use.target == names.SESSION.rpartition(".")[2]
            fix = findings.ANNOTATE_MANAGER if use.is_managed else findings.ANNOTATE
            fix = findings.ANNOTATE_FACTORY if is_made else fix
            fix = fix if code == "CV022" else None
            # On the sync side, another call gives it a sync one.
            callers = {use.code.caller, *(site.caller for site in sites)}
            is_shared = not callers.isdisjoint(facts.pinned.keys() - only_async) or any(map(self._gives_sync, sites))
            is_mixed = use.is_mixed or (code == "CV022" and is_shared)
            untyped = findings.GIVEN_BY_NAME if use in by_name else findings.UNTYPED
            detail, fix = (findings.MIXED, findings.SEPARATE) if is_mixed else (untyped, fix)
            if is_mixed and use in by_name:
                detail, fix = findings.MIXED_BY_NAME, findings.SEPARATE_IF_MEANT
            sources = self._sync_sources(use.code, *sites) if is_mixed else ()
            self._block(use.code, use.target, use.site, detail=detail, fix=fix, sources=sources)

    def _sync_sources(self, *places: Site[libcst.BaseExpression] | Site[libcst.Call]) -> tuple[str, ...]:
        """Return what gives the sync ones of the objects that calls have, or that ``with`` enters."""
        placed = [
            (node, place.scope)
            for place in places
            for node in (given_to(place.node) if isinstance(place.node, libcst.Call) else [place.node])
        ]
        return tuple(dict.fromkeys(name for node, scope in placed for name in self.flow.sync_sources(node, scope)))

    @cached_property
    def _called_elsewhere(self) -> dict[libcst.CSTNode, dict[str, libcst.Call]]:
        """What calls may run where no edge shows it: the methods that only have the right name count as well."""
        return {**self.unseen.methods_by_name, **self.facts.called_elsewhere}

    def _fate_at(self, code: Site[libcst.CSTNode]) -> Fate:
        """Return what becomes of a coroutine, also of one that is given back to a call which no edge shows."""
        fate = self.fates.of(code.node, code.module, code.caller)
        sites = [self.facts.calls_at[node] for node, found in self._called_elsewhere.items() if code.caller in found]
        fates: set[Fate] = set()
        for site in sites if fate == "returned" else ():  # a thread gives the coroutine as its result
            is_threaded = site.node in self.facts.threads
            fates.add("lost" if is_threaded else self.fates.of(site.node, site.module, site.caller))
        return next((one for one in WORST if one in fates), fate)

    def _gives_sync(self, site: Site[libcst.Call]) -> bool:
        return any(self.facts.symbols.origins.holds_sync(node, site.scope) for node in given_to(site.node))

    def _listeners_of_commits(self) -> set[libcst.CSTNode]:
        """Return the lambdas that listen for a commit on an async object: ``after_commit`` of kwik replaces them."""
        found: set[libcst.CSTNode] = set()
        for site in self.facts.graph.code.calls if self.listened else ():
            match site.node.args:
                case [target, libcst.Arg(value=libcst.SimpleString() as event), handler, *_]:
                    name = self.facts.symbols.resolve(site.node.func, site.scope)
                    place = _at(self.facts, replace(site, node=target.value, anchor=target.value))
                    if name == names.EVENT_LISTEN and event.evaluated_value in COMMIT and place in self.listened:
                        found.add(handler.value)
        return found

    def _is_opened_later(self, code: Site[libcst.CSTNode]) -> bool:
        """Tell whether other code opens a connection with ``async with``, which is right without an ``await``."""
        if not isinstance(code.node, libcst.Call) or code.scope not in self.facts.symbols.raw_functions:
            return False
        fates = self.facts.uses.held.fates(cast("Site[libcst.Call]", code), is_manager=True)
        entered = [
            CallSite(fate.scope.module, *astuple(self.facts.symbols.span_of(fate.scope.module, fate.node.item)))
            for fate in fates
            if fate.kind == "entered" and isinstance(fate.node, libcst.WithItem)
        ]
        is_known = {fate.kind for fate in fates} <= {"run", "entered"} and bool(fates)
        return is_known and all(place in self.entered for place in entered)

    def place_ends(self) -> None:
        """
        Record the methods of connections and transactions that are awaited, where only their way there shows it.

        What a list or an attribute has is followed to its uses, and no type tells what these are called on, or only
        that it is an ``object``.
        """
        facts, code = self.facts, self.facts.graph.code
        made = {node for node, manager in facts.uses.managers.items() if manager == "used"}
        methods = {site.node.func: site for site in code.calls}
        known = {*self.awaited, *self.run, *(site for site, _ in self.blocked)}
        typed = {*OWNERS, *CONVERTED_OWNERS}
        begun = [
            site
            for site in code.calls
            if site.node in made and (site.node in code.awaited or _at(facts, site) in self.awaited)
            if site.scope in facts.symbols.raw_functions
        ]
        fates = frozenset().union(*(facts.uses.held.fates(site, is_manager=True) for site in begun))
        for method in (methods[fate.node] for fate in fates if facts.uses.held.is_old(fate)):
            func, place = cast("libcst.Attribute", method.node.func), _at(facts, method)
            if place not in known and facts.symbols.type_of(func.value, method.scope) not in typed:
                self._block(method, func.attr.value, place, detail=findings.UNTYPED, fix=findings.ANNOTATE)

    # -- listeners ---------------------------------------------------------------------------------------------

    def place_listeners(self) -> None:
        """
        Decide for each listener on what may be an async object whether it belongs on the sync one inside.

        Not seen: that a property puts one on the session of its object, which some code makes with a sync one.
        """
        shared = self.facts.pinned.keys() & self.async_labels.keys()
        elsewhere = self.reader.elsewhere - self.final.running
        # A test that gives one of them a sync object does not keep the function sync.
        given_sync = {edge.callee for edge in self.facts.graph.edges if edge.node in self.facts.uses.sync_calls}
        given_sync |= self.facts.reached_with_sync
        for use in self.facts.uses.listeners:
            # A decorator that is defined in a function, and only written there, runs with the session of that one.
            is_async = self._gives_coroutine(use) or (not use.needs and self._is_any_async(use.takes))
            if use.holder in self.split:
                self._place_listener(use.code, use.target)
                continue
            if self._stays(use.code) and (use.needs or use.is_today or use.holder in self.facts.in_left_test):
                continue  # it gets an object of its own, as the finding for what it shares, or for the test, says
            if is_async and not use.is_mixed and use.target and (use.needs or use.holder not in given_sync):
                self.listened[use.site] = use.target
            elif is_async or (use.holder in (shared | elsewhere) and not use.needs):
                # Code that stays sync may give it another one, and it is not known what else finds it in a table.
                self._place_listener(use.code, use.target)

    def _stays(self, code: Site[libcst.CSTNode]) -> bool:
        """Tell whether some code is of the sync side, or left as a whole."""
        facts = self.facts
        is_kept = not isinstance(code.owner, FunctionInfo) and facts.config.matches_keep_sync(code.caller)
        return is_kept or code.caller in {*facts.pinned, *facts.in_task, *facts.in_left_test, *facts.excluded}

    def _place_listener(self, code: Site[libcst.BaseExpression], cls: str) -> None:
        """
        Record a listener on what is an async object in some cases, or may be of several async classes.

        In a function that both sides need, its finding is enough: each version has a session of one kind. So is that of
        a test that is left: its session has to become a sync one.
        """
        if code.caller in self.facts.in_left_test:
            return
        target = listened(code.node, code.scope, self.facts.symbols) if isinstance(code.node, libcst.Call) else None
        found, _, key = self._finding(code.owner, code.caller, None, module=code.module)
        reason, fix = findings.LISTENED_ASYNC, findings.ON_SYNC
        if cls == names.ASYNC_CLASSES[names.SESSIONMAKER].rpartition(".")[2]:
            fix = findings.ON_CLASS
        elif cls and target is not None:
            reason = findings.LISTENED_BOTH
            fix = findings.ON_EITHER.format(findings.shown(target), names.SYNC_MEMBERS[cls])
        name = findings.shortened(code.node).removesuffix("(...)")
        if code.caller in self.split:
            self._block(code, name, _at(self.facts, code))
            return
        blocked = Blocked(_at(self.facts, code), name, code.caller, found and "CV030", reason, fix=fix)
        self._record(blocked, ("", code.caller) if found else key)

    def place_handlers(self, annotations: Annotations) -> None:
        """
        Record what event handlers do with an async session that is not the one they are given.

        Of an object that some code makes with a sync session, it is reported only when another call in sight makes one
        with an async session. It is not of a context that no annotation names, as in ``def install(ctx)`` with a
        listener on ``ctx.session``, nor of what ``log or Log(session)`` makes when each call in sight gives a ``log``.
        """
        facts, handlers = self.facts, self._handlers
        known = {site for site, _ in self.blocked}

        for use in facts.uses.uses:
            is_open = use.holder in handlers and use.is_of_session and use.place == "body" and use.site not in known
            if is_open and self._uses_around(use, annotations):
                self._place_in_handler(use.site, use.target, use.holder)
        # Where a method uses the session of its object, that is the one entry: the calls of the method have none.
        reported = {item.holder for item, _ in self.blocked.values() if item.reason == findings.OF_HANDLER}
        for edge in facts.graph.edges:
            is_open = edge.caller in handlers and edge.callee in facts.reaching - reported and not edge.within
            if is_open and (
                self._gives_around(edge) or self._has_own_async(edge.caller, self._given_in(edge), annotations)
            ):
                self._place_in_handler(CallSite(edge.module, *astuple(edge.span)), edge.callee, edge.caller)
        given_away = {*self._with_given_session} - handlers.keys() - reported  # those have a finding of their own
        for site, name in self.unseen.given_in(handlers, sorted(given_away)):
            self._place_in_handler(_at(facts, site), name, site.caller)
        for reference in facts.graph.references:
            is_open = reference.holder in handlers and reference.function in given_away
            call = reference.receiver if is_open else None
            if call is not None and self._has_own_async(
                reference.holder, [arg.value for arg in call.args], annotations
            ):
                site = CallSite(reference.module, *astuple(facts.symbols.span_of(reference.module, call)))
                self._place_in_handler(site, reference.function, reference.holder)

    def _uses_around(self, use: Use, annotations: Annotations) -> bool:
        """Tell whether a use in what an event handler runs is of an async session that the handler is not given."""
        symbols, scope = self.facts.symbols, use.code.scope
        func = use.code.node.func if isinstance(use.code.node, libcst.Call) else None
        if not isinstance(func, libcst.Attribute):
            return self._is_any_async(use.takes)
        if may_be_inside(func.value, scope, symbols):
            return False
        value = value_behind(func.value, scope, symbols)
        # A parameter may get the session of the object when nobody gives another one.
        bindings = scope.bindings.get(func.value.value, ()) if isinstance(func.value, libcst.Name) else ()
        values = [value, *(one.value for one in bindings if isinstance(one, Assigned) and one.value is not None)]
        is_own = any(self._is_own(part, symbols.functions[use.holder]) for one in values for part in parts_of(one))
        if is_own and use.code.node in self.reader.async_uses:
            return True  # other code may make an object of the class with a sync session
        # An earlier run made the engine of a module async: nothing says of a use of it that it still becomes so. The
        # session of a context has an async type as well, and is the one that the handler made the context with.
        is_of_context = isinstance(value, libcst.Attribute) and self._is_context(value.value, scope)
        is_async = isinstance(func.value, libcst.Name) and symbols.type_of(func.value, scope) in ASYNC_ALREADY
        return (
            (is_async and not is_of_context)
            or self._is_any_async(use.takes)
            or self._has_own_async(use.holder, [value], annotations)
        )

    def _is_context(self, node: libcst.BaseExpression, scope: Scope) -> bool:
        return self.facts.symbols.is_subclass(self.facts.symbols.type_of(node, scope) or "", names.CONTEXT)

    def _given_in(self, edge: CallEdge) -> Iterator[libcst.BaseExpression]:
        """Yield what a call gives a function, also in a context or to the object of a method, which the code makes."""
        symbols, scope = self.facts.symbols, self.facts.symbols.scope_named(edge.caller, edge.module, edge.span)
        calls = [edge.node]
        for call in calls:  # it grows
            if isinstance(call, libcst.Call):
                given = [value_behind(arg.value, scope, symbols) for arg in call.args]
                yield from given
                made = [node for node in given if self._is_context(node, scope)]
                made += [value_behind(node, scope, symbols) for node in given_to(call)[len(call.args) :]]
                calls += [node for node in made if isinstance(node, libcst.Call) and node not in calls]

    def _is_any_async(self, functions: Iterable[str]) -> bool:
        return any(self._has_async_session(self.facts.symbols.functions[name]) for name in functions)

    def _gives_around(self, edge: CallEdge) -> bool:
        """Tell whether a call of a function that uses a session gives it an async one of the functions around."""
        is_used = edge.callee in self.facts.reaching and not edge.within
        is_given = edge.node in self.reader.giving or self._is_any_async(self.facts.uses.taken.get(edge.node, ()))
        return is_used and is_given

    def _is_of_event(self, edge: CallEdge) -> bool:
        """Tell whether a call is of a method of an object that has what an event handler is given: a sync session."""
        symbols = self.facts.symbols
        info = symbols.function_of.get(symbols.scope_named(edge.caller, edge.module, edge.span))
        func = edge.node.func if isinstance(edge.node, libcst.Call) else edge.node
        if info is None or not isinstance(func, libcst.Attribute):
            return False
        given = tuple((one.name, SYNC) for one in info.parameters if one.name != info.scope.self_name)
        return symbols.origins.value_for(func.value, info.scope, given).is_sync

    @cached_property
    def _handlers(self) -> dict[str, str]:
        """
        The event handlers, and the methods that they call, each with the handler.

        Not those that get a session of the functions around the handler, which the finding at the call covers, nor
        those of an object that is made with the session which the handler is given.
        """
        facts, functions = self.facts, self.facts.symbols.functions
        found = self._left_sync(self.reader.found_for) | {name: name for name in self._event_handlers}
        calls: dict[str, list[CallEdge]] = {}
        for edge in facts.graph.edges:
            calls.setdefault(edge.caller, []).append(edge)
        pending = list(found)
        for name in pending:  # it grows
            for edge in calls.get(name, ()):
                if functions[edge.callee].class_name and not self._gives_around(edge) and not self._is_of_event(edge):
                    run = dict.fromkeys((edge.callee, *facts.graph.overrides.get(edge.callee, ())), found[name])
                    new = {callee: handler for callee, handler in self._left_sync(run).items() if callee not in found}
                    found |= new
                    pending += new
        return found

    @cached_property
    def _event_handlers(self) -> list[str]:
        """The functions that SQLAlchemy calls for an event, and the methods that a subclass has in their place."""
        facts = self.facts
        found = [name for name, reason in facts.sync_only.items() if reason == EVENT_HANDLER]
        return list(dict.fromkeys(one for name in found for one in (name, *facts.graph.overrides.get(name, ()))))

    def _left_sync(self, functions: Mapping[str, str]) -> dict[str, str]:
        """Return the part of a table of functions with those that are no coroutine functions."""
        left_out = self.converted | self.facts.asynchronous
        return {name: value for name, value in functions.items() if name not in left_out}

    @cached_property
    def _given_by_handlers(self) -> dict[str, str]:
        """The functions that only event handlers give an async object, each with the handler."""
        given = self._left_sync(self.reader.in_handlers)
        return {name: handler for name, handler in given.items() if name not in self.reader.elsewhere}

    def _handler_of(self, function: str) -> str | None:
        """Return the event handler that has to use what it is given where a function uses an async object."""
        return self._handlers.get(function) or self._given_by_handlers.get(function)

    def _has_own_async(self, method: str, nodes: Iterable[libcst.BaseExpression], annotations: Annotations) -> bool:
        """
        Tell whether one of ``nodes`` is a session of the object of a method, ``self.session``, async in each.

        A context that the object has counts as well, and one that ``partial`` gives.
        """
        symbols, info = self.facts.symbols, self.facts.symbols.functions[method]
        for node in nodes:
            if self._is_own(node, info):
                cls = symbols.type_of(node.value, info.scope) or "" if isinstance(node, libcst.Attribute) else ""
                name = node.attr.value if isinstance(node, libcst.Attribute) else ""
                is_of_context = symbols.is_subclass(cls, names.CONTEXT) and name == CONTEXT_SESSION
                if is_of_context or self._is_context(node, info.scope) or annotations.has_async(cls, name):
                    return True
        return False

    def _is_own(self, node: libcst.BaseExpression, function: FunctionInfo) -> bool:
        """Tell whether an expression starts from the object of a method, or from what ``partial`` gives a handler."""
        while isinstance(node, libcst.Attribute):
            node = node.value
        own = {function.scope.self_name, *self._bound.get(function.name, ())}
        return isinstance(node, libcst.Name) and node.value in own

    def _place_in_handler(self, site: CallSite, target: str, holder: str) -> None:
        fix = self._use_given(self._handler_of(holder) or holder, findings.USE_GIVEN, holder=holder)
        self._record(Blocked(site, target, holder, "CV030", findings.OF_HANDLER, fix=fix), ("", holder))

    def _use_given(self, handler: str, fix: str, *, holder: str) -> str:
        """Return what the code of ``holder``, run by an event handler, has to do instead of using an async object."""
        given = [name for name in self._parameters_of(handler) if name not in self._bound.get(handler, ())]
        given = given or ["session"]
        # Those of ``after_insert`` are ``mapper, connection, target``.
        name = next((name for name in given if name.lstrip("_").startswith(NAMES_OF_GIVEN)), given[0])
        return fix.format("the handler" if handler == holder else f"the handler `{handler}`", name)

    def _parameters_of(self, function: str) -> list[str]:
        info = self.facts.symbols.functions[function]
        return [one.name for one in info.parameters if one.name != info.scope.self_name]

    @cached_property
    def _bound(self) -> dict[str, set[str]]:
        """The parameters of each event handler that ``partial`` fills where it is given, and not SQLAlchemy."""
        symbols, found = self.facts.symbols, dict[str, set[str]]()
        for one in self.facts.graph.references:
            call = one.call if one.function in self._event_handlers else None
            scope = symbols.scope_named(one.holder, one.module, one.span)
            if call is not None and symbols.resolve(call.func, scope) == names.PARTIAL:
                named = [arg.keyword.value for arg in call.args if arg.keyword is not None]
                by_place = self._parameters_of(one.function)[: len(call.args) - len(named) - 1]
                found.setdefault(one.function, set()).update(named, by_place)
        return found

    def place_wrappers(self) -> None:
        """
        Record what the decorators of converted functions do around the coroutine without awaiting it.

        For one that an earlier run converted, ``report_calls`` asks what becomes of the calls in a wrapper. An ``async
        def`` one that only has a thread call it is never right.
        """
        facts = self.facts
        for function in sorted(self.coroutines):
            info = facts.symbols.functions[function]
            for around in facts.uses.decorators.of(info).around:
                if around.wrapper is None:
                    self._place_library(function, around)
                elif function in self.converted or info.is_generator or around.doings == (IN_A_THREAD,):
                    self._place_wrapper(function, around, around.wrapper)
            if info.pytest_role is not None and not info.is_generator:
                self._place_hidden(function)
            if not facts.uses.decorators.give_coroutine(info):
                self._place_unknown(function)

    def _place_hidden(self, function: str) -> None:
        """Record the plain wrappers around a test or fixture: pytest awaits what a coroutine function gives alone."""
        stack, hiding = self.facts.uses.decorators.of(self.facts.symbols.functions[function]), []
        for around in stack.wrappers:  # from the nearest one out
            if around.wrapper is not None:
                hiding = [] if around.wrapper.node.asynchronous is not None else [*hiding, (around.wrapper, around)]
        for wrapper, around in hiding:
            for call in around.calls:
                site = CallSite(wrapper.scope.module, *astuple(self._span(wrapper, call)))
                self._place_around(site, function, wrapper.name, findings.DECORATED, findings.AWAIT_IN_WRAPPER)

    def _place_wrapper(self, function: str, around: Around, wrapper: RawFunction) -> None:
        """Record the calls of a function in a wrapper: the wrapper has one finding, whatever it is around."""
        is_async = wrapper.node.asynchronous is not None
        fix = findings.AWAIT_IN_WRAPPER
        if self.facts.symbols.functions[function].is_generator:
            fix = findings.ITERATE_IN_WRAPPER
        elif around.below is not None:
            fix = findings.AWAIT_BELOW.format(around.below.name)
        elif is_async:
            fix = findings.AWAIT_OR_THREAD if IN_A_THREAD in around.doings else findings.AWAIT_IT_THERE
        is_generator = self.facts.symbols.functions[function].is_generator
        reason = findings.READ_BY_WRAPPER if is_generator else findings.AROUND.format(findings.listed(around.doings))
        module = wrapper.scope.module
        is_wrong = function in self.converted or around.doings == (IN_A_THREAD,)
        for call in around.calls:
            if is_wrong or self.fates.is_read_as_sync(call, module, wrapper.name):
                site = CallSite(module, *astuple(self._span(wrapper, call)))
                self._place_around(site, function, wrapper.name, reason, fix)

    def _span(self, wrapper: RawFunction, call: libcst.Call) -> Span:
        return self.facts.symbols.span_of(wrapper.scope.module, call)

    def _place_around(self, site: CallSite, function: str, wrapper: str, reason: str, fix: str) -> None:
        facts = self.facts
        code = None if wrapper in facts.in_task or wrapper in facts.excluded else "CV022"
        self._record(Blocked(site, function, wrapper, code, reason, fix=fix), ("wrapper", wrapper))

    def _place_library(self, function: str, around: Around) -> None:
        """Record a decorator of a library that takes a plain wrapper for a sync function."""
        decorator, below = around.decorator, around.below
        if decorator is None:
            return
        name = _name_of(decorator, self.facts.symbols)
        hides = "" if below is None else below.name
        reason, fix = findings.LIBRARY_AROUND.format(name, hides), findings.AWAIT_BELOW.format(hides)
        self._record(
            Blocked(_at(self.facts, decorator), function, function, "CV022", reason, fix=fix), ("stack", function)
        )

    def _put_by_unknown(self, info: FunctionInfo) -> list[str]:
        """Return what the decorators of a function put in its place, of which it is not known what they give."""
        unknown = self.facts.uses.decorators.of(info).unknown
        return sorted({name for site in unknown for name in self.facts.graph.made_by.get(site.node, ())})

    def _place_unknown(self, function: str) -> None:
        """Record the calls of a function in the wrappers of a decorator of which it is not known what it gives."""
        facts = self.facts
        info = facts.symbols.functions[function]
        others = self._put_by_unknown(info)
        fix = findings.ITERATE_IN_WRAPPER if info.is_generator else findings.AWAIT_IN_WRAPPER
        if any(name in facts.asynchronous for name in others):
            return  # the decorator has a wrapper for coroutines
        is_new = function in self.converted
        for name in others:
            decorator = facts.symbols.functions.get(name.rpartition(".<locals>.")[0])
            wrapper = facts.symbols.raw_functions[facts.symbols.functions[name].scope]
            for parameter in () if decorator is None else decorator.parameters:
                calls = () if parameter.name in wrapper.scope.bindings else calls_of(wrapper, parameter.name)
                module = wrapper.scope.module
                for call in calls:
                    site = CallSite(module, *astuple(self._span(wrapper, call)))
                    reason = findings.READ_BY_WRAPPER if info.is_generator else findings.DECORATED
                    if is_new or (info.is_generator and self.fates.is_read_as_sync(call, module, name)):
                        self._place_around(site, function, name, reason, fix)

    def place_references(self, *, with_values: bool) -> None:
        """
        Record the coroutines that are passed on or kept in a table, where nothing says who calls them.

        One that an earlier run converted has a finding again when that run had to ask for an edit: where something in
        sight drops its coroutine, and, as a ``CV011``, where nothing in sight calls it. An async root has one only for
        what drops it in sight. In a task of Celery that is split, those that were ``async def`` before any run count as
        well: see ``gives_coroutine``.
        """
        facts = self.facts
        in_threads = {(edge.node, edge.callee) for edge in facts.graph.edges if edge.kind in {"thread", "run_sync"}}
        called = self._called_families()
        seen: set[str] = set(self.commands)
        """Those with a finding, which has to be the only one that says that nothing calls the function."""
        kept: set[str] = set()
        self.covered = {*self.awaited, *self.entered, *self.run, *(site for site, _ in self.blocked)}
        self.in_wrappers = {(item.target, item.holder) for item, key in self.blocked.values() if key[0] == "wrapper"}
        for reference in sorted(facts.graph.references, key=_is_default):  # after what is in the table
            function = reference.function
            # No registration, and maybe of a function that an earlier run converted: that one has left the task whole.
            is_in_task = facts.is_in_split_task(reference.holder)
            is_coroutine = function in self.coroutines or (is_in_task and function in facts.asynchronous)
            if not is_coroutine or (reference.receiver, function) in in_threads:
                continue
            if self._is_looked_at(reference) or self._is_for_client(reference):
                continue
            if self._is_given_by_fixture(reference) or self._place_passed(reference):
                continue
            if not with_values or self._place_generator(reference):
                continue
            # What a function of the project makes of another one is in the table, and not that one.
            table = None if facts.references.given_to(reference) is not None else reference.table
            tables = facts.references.tables
            scope = facts.symbols.scope_named(reference.holder, reference.module, reference.span)
            is_gathered = table is None and tables.is_gathered(reference.call, reference.node, scope)
            if is_gathered and tables.calls_of(reference.node):
                table = reference.call
            is_followed = self._place_in_object(reference) if table is None else self._place_in_table(reference, table)
            if is_followed is not None:
                kept.add(function)
            elif (
                not self._place_received(reference)
                and function not in seen
                and not self._is_hidden(reference)
                and not self._takes_coroutines(reference)
            ):
                is_reported = self._place_value(reference, is_called=facts.families.of(function)[0] in called)
                seen |= {function} if is_reported else set()
        registered = self._place_registered() if with_values else set()
        for name in sorted(self.coroutines - seen - kept) if with_values else ():
            self._place_decorated(name, called, is_registered=name in registered)

    def _is_for_client(self, reference: ValueReference) -> bool:
        """Tell whether kwik's client gets a function, and nothing in sight drops what a call from there gives."""
        is_given = reference.node in self.facts.fixtures.for_client
        return is_given and self._kept(reference).handling in {"alone", "awaited"}

    def _is_of_framework(self, function: str) -> bool:
        """Tell whether a registration, or the configuration, makes a function a root: what calls it awaits it."""
        reasons = {*self.facts.roots.async_reasons.get(function, ())} - {ALREADY_ASYNC}
        return bool(reasons) and reasons.isdisjoint({TEST, FIXTURE}) and function not in self.facts.forced

    def _is_hidden(self, reference: ValueReference) -> bool:
        """Tell whether a star import may hide what gets a function: that import has the entry."""
        if reference.receiver is None:
            return False
        scope = self.facts.symbols.scope_named(reference.holder, reference.module, reference.span)
        calls = [call for call in (reference.call, reference.receiver) if call is not None]
        return any(self.hidden.is_behind(call.func, scope) for call in calls)

    def _place_method_values(self) -> None:
        """Record the coroutines of kwik and of sessions that are named."""
        for use, reference in self.facts.method_values:
            is_of_run_sync = use.place == "run_sync" and use.is_of_session  # it has the sync one there
            if self._gives_coroutine(use) and not is_of_run_sync and not self._is_looked_at(reference):
                self._place_method_value(reference)

    def _place_method_value(self, reference: ValueReference) -> None:
        """Record a coroutine of kwik or of a session that is named, as a converted function that is named."""
        facts, scope = self.facts, self.facts.symbols.scope_named(reference.holder, reference.module, reference.span)
        call = reference.receiver
        name = None if call is None else facts.symbols.resolve(call.func, scope)
        method = call.func.attr.value if call is not None and isinstance(call.func, libcst.Attribute) else ""
        # As the key of a dictionary, it is only looked up.
        place = 1 if method in names.SET_ITEM_METHODS else 0 if method in names.ITEM_METHODS else None
        is_key = call is not None and place is not None and argument(call, place) is reference.node
        # The ``start`` of a task group is awaited, and other objects may have one too.
        is_group = method != names.START or call in facts.graph.code.awaited or call in facts.uses.run_by
        # A method of that name of an object of the project does what its body says.
        is_own = call is not None and bool(facts.symbols.definitions_behind(call.func, scope))
        is_awaited = name in names.CALL_COROUTINE_FUNCTIONS or (method in names.CALL_COROUTINE_METHODS and not is_own)
        if is_key or (is_awaited and is_group) or facts.uses.held.are_items_run(call, scope):
            return
        if self._place_passed(reference):
            return
        table = None if facts.references.given_to(reference) is not None else reference.table
        found = self._place_in_object(reference) if table is None else self._place_in_table(reference, table)
        if found is None and not self._place_received(reference):
            site = _place_of(reference)
            reason, fix = findings.PASSED_ON, findings.AWAIT_VALUE
            item = Blocked(site, reference.function, reference.holder, "CV011", reason, fix=fix)
            self._record(item, ("value", site))

    def _is_looked_at(self, reference: ValueReference) -> bool:
        """Tell whether a function is named only to say something of it, as ``iscoroutinefunction(load)`` does."""
        symbols, call = self.facts.symbols, reference.receiver
        scope = symbols.scope_named(reference.holder, reference.module, reference.span)
        return call is not None and symbols.resolve(call.func, scope) in names.ONLY_LOOKED_AT

    @cached_property
    def _called_parameters(self) -> list[tuple[Site[libcst.Call], str, str]]:
        """The calls of parameters that are given an async session, each with the parameter and its function."""
        return list(self.unseen.parameters())

    @cached_property
    def _open_parameters(self) -> set[tuple[str, str]]:
        return {(function, parameter) for _, parameter, function in self._called_parameters}

    def place_parameters(self) -> None:
        """
        Record the calls of parameters that are given an async session and that nothing awaits.

        A function that one of them certainly gets, and that becomes a coroutine, has the finding instead: the same
        ``await`` is missing. So has a table that the call takes the function from, as ``parametrize`` gives them. In a
        function that an earlier run made ``async def``, and that only a task leads to which is left, the entry of the
        task says what to do about the call.
        """
        # What an earlier run made a coroutine function has its entry in the lambda that calls it.
        already = (use for use in self.facts.uses.uses if use.target in self.facts.asynchronous)
        for use in already if self._called_parameters else ():
            node = use.code.within[-1] if use.place == "lambda" else None
            given = None if node is None else self.facts.references.given_lambda(node)
            if given is not None and given[0].handling == "called" and given[2] is not None:
                self.called_there.add((given[1].name, given[2]))
        for site, parameter, function in self._called_parameters:
            is_told = (function, parameter) in self.called_there or site.node in self.of_kept
            if site.caller in self.facts.of_left_tasks or is_told:
                continue
            place, fix = _at(self.facts, site), findings.MAKE_IT_ASYNC
            what = "session" if self.unseen.gives_async(site) else "connection"
            if (connection := self.unseen.connection_given(site)) is not None:
                fix = findings.OR_SYNC_CONNECTION.format(fix, through_run_sync(site.node, connection))
            reason = findings.CALLS_WITH_ASYNC.format(what, parameter)
            blocked = Blocked(place, parameter, site.caller, "CV011", reason, fix=fix)
            self._record(blocked, ("parameter", place))

    def out_of_sight(self) -> dict[str, str]:
        """
        Return the functions that stay sync and may be given an async session, each with the reason.

        That other code gives one of them a sync session does not matter: it needs both then. One that an event handler
        gives it has its finding there.
        """
        return self._reasons_out_of_sight

    @cached_property
    def _reasons_out_of_sight(self) -> dict[str, str]:
        return self.unseen.reasons([*self._with_given_session, *self._passing], handlers=self._handlers)

    def giving_to_kept(self) -> frozenset[str]:
        """Return the functions that give a session to a coroutine function which is a value, directly or not."""
        facts, uses = self.facts, self.facts.uses
        settled = facts.graph.code.awaited | uses.run_by.keys()
        calls = {site.node for site in facts.graph.code.calls} - settled
        found = {site.caller for name in self.coroutines for site in self.unseen.calls_of_kept(name, calls)}
        with_session = uses.sync_calls | uses.passes.keys() | uses.taken.keys()
        given = [one for one in facts.graph.references if one.function in self.coroutines]
        found |= {one.holder for one in given if one.receiver in with_session}
        callers: dict[str, list[str]] = {}
        for edge in facts.graph.edges:
            # What a function is given and passes on may be the session, when nothing says what it is.
            args = edge.node.args if isinstance(edge.node, libcst.Call) else ()
            scope = facts.symbols.scope_named(edge.caller, edge.module, edge.span)
            caller = facts.symbols.function_of.get(scope)
            own = {one.name for one in caller.parameters if one.type is None} if caller is not None else set()
            is_own = any(isinstance(arg.value, libcst.Name) and arg.value.value in own for arg in args)
            if is_own or edge.node in with_session:
                callers.setdefault(edge.callee, []).append(edge.caller)
        return frozenset(nearest(dict.fromkeys(found, ""), callers))

    @cached_property
    def _passing(self) -> dict[str, tuple[str, ...]]:
        """The functions that give such a function the session, and may get it themselves, each with those."""
        facts, own = self.facts, self._with_given_session
        settled = self.converted | facts.asynchronous | self.final.running | facts.in_task.keys() | facts.excluded
        found = self.unseen.passing(own, without=settled | self._handlers.keys()) if own else {}
        return {name: callees for name, callees in sorted(found.items()) if name not in own}

    def passed_on(self, given: Collection[str]) -> dict[str, tuple[str, ...]]:
        """Return the functions that those ``given`` a session out of sight pass it on to, by the one that does."""
        found = {name: self._passing[name] for name in given if name in self._passing}
        for callees in [*found.values()]:
            pending = [*callees]
            for name in pending:  # it grows
                if name in self._passing and name not in found:
                    found[name] = self._passing[name]
                    pending += found[name]
        return found

    @cached_property
    def _with_given_session(self) -> list[str]:
        """The functions that stay sync, use a session that they are given, and that nothing runs in the event loop."""
        facts = self.facts
        running = self.final.running - facts.pinned.keys()  # a test may lead to one that stays sync
        settled = self.converted | facts.asynchronous | running | facts.in_task.keys() | facts.excluded
        settled |= self.right_elsewhere
        in_lambdas = {
            use.holder
            for use in facts.uses.uses
            if use.place == "lambda" and use.is_of_session and not (use.is_done or use.needs or use.is_untold)
            if use.holder in facts.symbols.functions
        }
        own = {name for name in facts.with_sessions if self._is_given(name)} | in_lambdas
        return sorted(own - settled)

    @cached_property
    def right_elsewhere(self) -> frozenset[str]:
        """The functions that only give back coroutines of a session, to calls without an edge that await them."""
        found = {name for functions in self._called_elsewhere.values() for name in functions}
        uses = {name: self.facts.with_sessions[name] for name in sorted(found & self.facts.with_sessions.keys())}
        others = self.converted | self.facts.asynchronous
        return frozenset(
            name
            for name, own in uses.items()
            if name not in others and all(self._fate_at(use.code) == "used" for use in own)
        )

    def given_away(self, others: Mapping[str, str]) -> dict[str, str]:
        """Return those that a decorator gives away, without the ``others`` and those that have a sync session."""
        facts = self.facts
        settled = self.converted | facts.asynchronous | self.final.running | facts.pinned.keys() | facts.apart
        left = facts.with_sessions.keys() - settled - others.keys()
        return self.unseen.given_away(filter(self._is_given, sorted(left)))

    def _is_given(self, name: str) -> bool:
        return name in self.facts.symbols.functions and self.facts.uses_given_session(name)

    def _place_registered(self) -> set[str]:
        """
        Return the functions that decorators keep or give away, and record them with one finding for each place.

        That is the first one that is not right: a table is when each call from there is awaited, or its function asks
        what it calls. Of what the framework calls as well, only one from which a call in sight drops the coroutine.
        """
        facts, found = self.facts, set()
        for name in sorted(self.coroutines):
            is_new, is_open = name in self.converted, self._is_unrooted(name)
            if not is_open and not self._is_of_framework(name):
                continue
            places = facts.registries.places_of(name)
            found |= {name} if places else set()
            for place in places:
                kept = self._read_kept(partial(facts.references.kept_by, place.node), name)
                if kept.handling == "awaited" or self._is_known(name, kept, is_new=is_new, is_open=is_open):
                    continue
                site = CallSite(place.scope.module, *astuple(facts.symbols.span_of(place.scope.module, place.node)))
                code, reason = "CV011", findings.REGISTERED.format(place.scope.name, "it")
                if kept.handling in findings.TAKEN_ELSEWHERE:
                    code, elsewhere = self._why_kept(kept, findings.TAKEN_ELSEWHERE, is_new=is_new)
                    reason += elsewhere
                self._note_calls(kept, facts.references.tables.put_in(place.node), name)
                self._record(Blocked(site, name, place.scope.name, code, reason), ("registry", site))
                break
        return found

    def place_plain(self) -> None:
        """
        Record the plain functions that are given or kept somewhere, when code awaits what a call of them gives.

        That fails, and it is what follows when somebody awaits all that is called from a table, as its entry says. Code
        that asks what it has got knows what to do.
        """
        facts, code = self.facts, self.facts.graph.code
        awaited = (code.awaited & facts.calls_at.keys()) - {site.node for site in code.entered}
        if not awaited:
            return
        asking = {
            site.caller
            for site in code.calls
            if facts.symbols.resolve(site.node.func, site.scope) in names.ASKS_FOR_COROUTINE | names.ASKS_FOR_AWAITABLE
        }
        asking |= {edge.caller for edge in facts.graph.edges if edge.callee in asking}
        plain = {name for name in {one.function for one in facts.graph.references} if self._is_plain(name)}
        for reference in facts.graph.references:
            if reference.holder in facts.in_task or reference.holder in facts.excluded:
                continue
            sites = facts.calls_from(reference) if reference.function in plain else []
            # So does code that awaits some of the calls and not the others.
            knowing = asking | {site.caller for site in sites if site.node not in awaited}
            found = [site for site in sites if site.caller not in knowing]
            if found:
                first, caller = min((_at(facts, site), site.caller) for site in found)
                reason, place = findings.AWAITED_PLAIN.format(caller, first.line), _place_of(reference)
                blocked = Blocked(
                    place, reference.function, reference.holder, "CV022", reason, fix=findings.MAKE_ASYNC_TOO
                )
                self._record(blocked, ("read", place))
        for site, node, calls in plain_lambdas(facts, self._is_plain):
            knowing = asking | {one.caller for one in calls if one.node not in awaited}
            found = [one for one in calls if one.caller not in knowing]
            if found:
                first, caller = min((_at(facts, one), one.caller) for one in found)
                place = CallSite(site.module, *astuple(facts.symbols.span_of(site.module, node)))
                reason, text = findings.AWAITED_PLAIN.format(caller, first.line), findings.shown(node)
                blocked = Blocked(place, text, site.caller, "CV022", reason, fix=findings.GIVE_ASYNC_TOO)
                self._record(blocked, ("read", place))

    def _is_plain(self, function: str) -> bool:
        """
        Tell whether it is certain that a function gives nothing to await, and no other entry says so.

        One that may be given an async session has to become a coroutine function for that, as its ``CV021`` says.
        """
        facts = self.facts
        if self._is_stub(function) or not self.coroutines.isdisjoint(facts.families.of(function)):
            return False
        is_plain = gives_plain_value(function, facts) and not self._gives_awaitable(function)
        return is_plain and function not in self._reasons_out_of_sight

    def _place_generator(self, reference: ValueReference) -> bool:
        """
        Record an async generator that was one before the run, when a call from where it is given or kept reads it.

        What reads it as an async one knows of it. Return whether nothing else is to be asked: its calls are in sight,
        or it is a context manager, which is no coroutine, and of which ``report_calls`` names each plain ``with``.
        """
        facts, info = self.facts, self.facts.symbols.functions[reference.function]
        if reference.function in self.converted or not info.is_generator:
            return False
        if names.ASYNC_CONTEXT_MANAGER in info.decorators:
            return True
        found = facts.calls_from(reference)
        for site in found:
            if self.fates.is_read_as_sync(site.node, site.module, site.caller):
                line = facts.symbols.span_of(site.module, site.node).line
                reason, place = findings.READ_AS_SYNC.format(site.caller, line), _place_of(reference)
                blocked = Blocked(place, reference.function, reference.holder, "CV022", reason, fix=findings.READ_IT)
                self._record(blocked, ("read", place))
        return bool(found)

    def _takes_coroutines(self, reference: ValueReference) -> bool:
        """
        Tell whether what a function is given to is right for one that an earlier run converted.

        That is kwik, which awaits what it is given in 2.0, like other libraries, and what code awaits. A test shows
        when it runs that nothing awaits a function of its own; one that a test puts in the place of a plain function is
        wrong, and so is one for ``call_sync``. Of one that its outer function gives back, as decorators do, the calls
        in sight have their own findings.
        """
        facts, function, receiver = self.facts, reference.function, reference.receiver
        if self._is_new(reference) or facts.references.replaces(reference):
            return False
        is_given_back = reference.use == "value" and function.startswith(f"{reference.holder}.{LOCALS}.")
        if facts.is_test_code(function) or is_given_back:
            return True
        if receiver is None:
            return False
        scope = facts.symbols.scope_named(reference.holder, reference.module, reference.span)
        name = facts.symbols.resolve(receiver.func, scope) or ""
        if name == names.BRIDGE_CALL:
            return False
        if isinstance(receiver.func, libcst.Attribute):
            name = facts.symbols.type_of(receiver.func.value, scope) or name
            if receiver.func.attr.value in names.STARTING_METHODS:
                return True
        is_known = name.startswith(names.TAKE_COROUTINE_FUNCTIONS)
        return is_known or self.fates.is_used(receiver, reference.module, reference.holder)

    @cached_property
    def _registered(self) -> list[CallSite]:
        """The registrations on an object that is not known, which have their entry: that asks what calls a function."""
        found = (item for item in self.facts.roots.unfollowed if item.problem == UNKNOWN_RECEIVER)
        return [CallSite(item.module, *astuple(item.span)) for item in found]

    def _place_value(self, reference: ValueReference, *, is_called: bool) -> bool:
        """Record a function that is a value: it may be called from anywhere. Return whether there is a finding."""
        function, holder = reference.function, reference.holder
        if any(place.has(_place_of(reference)) for place in self._registered):
            return False
        scope = self.facts.symbols.scope_named(holder, reference.module, reference.span)
        is_new = self._is_new(reference)
        # Celery awaits nothing, whatever else calls the function.
        is_for_celery = reference.receiver is not None and is_task(reference.receiver.func, scope, self.facts.symbols)
        if not is_for_celery and (not self._is_open(reference) or (is_called and not is_new)):
            return False  # what is in sight awaits it, or has a finding, and somebody has said what is not
        code, reason = _unseen(is_new=is_new or is_for_celery), findings.IN_TABLE
        if is_called and not is_for_celery:
            code, reason = "CV011", findings.PASSED_ON
        is_given = reference.use == "value" and function.startswith(f"{holder}.{LOCALS}.")
        fix = findings.AWAIT_CLOSURE.format(holder) if is_given else None
        if is_for_celery:
            fix = findings.RUN_AS_TASK.format(function.rpartition(".")[2], function)
        self._record(Blocked(_place_of(reference), function, holder, code, reason, fix=fix), ("value", function))
        return True

    def _is_new(self, reference: ValueReference) -> bool:
        """
        Tell whether this run is the first that can say something of a function where it is given away or kept.

        It is so for one that becomes a coroutine now, and in a task of Celery that is split now: the run that has made
        the function a coroutine had left the task as a whole. What kwik or a session has is asked about in each run.
        """
        is_own = reference.function in self.facts.symbols.functions
        return not is_own or reference.function in self.converted or self.facts.is_in_split_task(reference.holder)

    def _is_open(self, reference: ValueReference) -> bool:
        """Tell whether nobody has said that what is not in sight awaits a function; a task registers nothing."""
        return self._is_unrooted(reference.function) or self.facts.is_in_split_task(reference.holder)

    def _is_held(self, call: libcst.CSTNode, function: str) -> bool:
        """Tell whether something awaits or runs what a call of a converted function gives, which is right as it is."""
        is_own = function in self.facts.symbols.functions
        is_same = not is_own or self.facts.gives_the_same(function, self.converted)
        return call in self.facts.uses.run_by and is_same

    def _is_run(self, site: Site[libcst.Call], function: str, *, or_passed: bool = False) -> bool:
        """
        Tell whether a call is awaited or run by something, now or once converted, or has a finding of its own.

        With ``or_passed``, one whose coroutine goes to code that is not in sight counts as well. It has a finding too
        where a task of Celery is not split because of what the call gives to ``function``: this is recorded like the
        other calls in the task.
        """
        facts, place = self.facts, _at(self.facts, site)
        task = facts.tasks.get(facts.in_task.get(site.caller, ""))
        if task is not None and task.problem is not None and place.has(task.problem.site):
            self._record(Blocked(place, function, site.caller, None, findings.TASK), ("", site.caller))
            return True
        is_run = site.node in facts.graph.code.awaited or self._is_held(site.node, function)
        if function not in self.converted:  # what gives back its coroutine may be right by now
            fate = self.fates.of(site.node, site.module, site.caller)
            is_run = fate == "used" or (or_passed and fate == "unknown")
        return is_run or place in self.covered

    def _kept(self, reference: ValueReference) -> Kept:
        return self._read_kept(partial(self.facts.references.kept, reference), reference.function)

    def _read_kept(self, read: Callable[[Callable[[Site[libcst.Call]], bool]], Kept], function: str) -> Kept:
        """Return what ``read`` says is done with a function, given what tells whether a call of it is right."""
        kept = read(lambda site: self._is_run(site, function))
        if kept.handling == "called" and function not in self.converted:
            other = read(lambda site: self._is_run(site, function, or_passed=True))
            return kept if other.handling in DROPS else replace(kept, handling="passed")
        return kept

    def _note_calls(self, kept: Kept, nodes: Iterable[libcst.BaseExpression], function: str) -> None:
        """Note what the finding for a function is about: what calls it from there, and the place that it names."""
        sites = (site for node in nodes for site in self.facts.references.tables.calls_of(node))
        self.of_kept |= {site.node for site in sites if not self._is_run(site, function)}
        if kept.node is not None:
            self.of_kept.add(kept.node)

    def _place_in_table(self, reference: ValueReference, table: libcst.BaseExpression) -> bool:
        """
        Record a function in a table, unless what calls it from there awaits it.

        A table has one finding for all the functions of which the same is to be said. Return whether there is one.
        """
        if table in self.facts.graph.code.compared:
            return False
        kept = self._kept(reference)
        is_compared = kept.node is None and self.facts.references.tables.is_compared(reference.node)
        is_told = is_compared or reference.node in self.raised or self._is_hidden(reference)
        if kept.handling == "awaited" or (kept.handling == "alone" and is_told):
            return False
        site = CallSite(reference.module, *astuple(self.facts.symbols.span_of(reference.module, table)))
        code, reason = self._why_kept(kept, findings.KEPT_IN_TABLE, is_new=self._is_new(reference))
        if self._is_told(reference, kept):
            return False
        self._note_calls(kept, [reference.node], reference.function)
        fix = self._await_from(kept, site.module)
        blocked = Blocked(_place_of(reference), reference.function, reference.holder, code, reason, fix=fix)
        self._record(blocked, ("table", (site, code, reason)))
        return True

    def _await_from(self, kept: Kept, module: str) -> str | None:
        """Return how the call of what a table has can be awaited, None when no such call is in sight."""
        if kept.node is None or kept.handling not in findings.AWAIT_CALL:
            return None
        line = f"line {self.facts.symbols.span_of(kept.module, kept.node).line}"
        fix = findings.AWAIT_CALL[kept.handling].format(line if kept.module == module else f"{line} of `{kept.module}`")
        return fix if self._awaits(self.facts.symbols.functions.get(kept.holder)) else fix + findings.AROUND_CALL

    def _place_in_object(self, reference: ValueReference) -> bool | None:
        """
        Record a function that an object has as an attribute, or that has another name, by the calls from there.

        Return whether there is a finding, and None when no such calls are in sight.
        """
        kept = self._kept(reference)
        # What else is done with another name of a function is found where that is.
        is_name = reference.use != "argument" and reference.node not in self.facts.references.tables.put_later
        is_right = kept.handling == "awaited" or (kept.handling == "given" and is_name)
        if kept.handling == "alone" or is_right:
            return False if is_right else None
        code, reason = self._why_kept(kept, findings.KEPT_IN_OBJECT, is_new=self._is_new(reference))
        if self._is_told(reference, kept):
            return False
        if _is_default(reference) and kept.node in self.of_kept:
            return True  # the finding of the table names the call
        self._note_calls(kept, [reference.node], reference.function)
        site, fix = _place_of(reference), None if kept.handling == "passed" else findings.AWAIT_ATTRIBUTE
        self._record(Blocked(site, reference.function, reference.holder, code, reason, fix=fix), ("value", site))
        return True

    def _is_told(self, reference: ValueReference, kept: Kept) -> bool:
        """Tell the same of a function where it is named."""
        is_new, is_open = self._is_new(reference), self._is_open(reference)
        return self._is_known(reference.function, kept, is_new=is_new, is_open=is_open)

    def _is_known(self, function: str, kept: Kept, *, is_new: bool, is_open: bool) -> bool:
        """
        Tell whether there is nothing to say again of what may await a function, or may not.

        The run that converted it has asked to check that, and nothing here shows whether somebody did. Of an async root
        it is known that what is not in sight awaits it: a call in sight that may be of it, and drops its coroutine, has
        its entry all the same.
        """
        if not is_open:
            # What awaits a route or a dependency is the framework, and no other code that gets its coroutine.
            is_set = CONFIGURED in self.facts.roots.async_reasons.get(function, ())
            is_dropped = kept.handling in DROPS or (kept.is_dropped and is_new and is_set)
            return not is_dropped and (is_set or kept.handling != "passed")
        return not is_new and kept.handling in {"given", "unknown"}

    def _why_kept(self, kept: Kept, texts: Mapping[str, str], *, is_new: bool) -> tuple[str, str]:
        """
        Return the code and the reason of a finding for a function that a table or an object has.

        That of an object names the other calls too. A table has one for all of its functions, which may differ there.
        """
        if kept.handling == "alone" or kept.node is None:
            return _unseen(is_new=is_new), findings.IN_TABLE_ALONE
        line = self.facts.symbols.span_of(kept.module, kept.node).line
        code = "CV022" if kept.handling in {"called", "threaded"} else "CV011"
        reason = texts[kept.handling].format(kept.holder, line, kept.attribute)
        if texts is findings.KEPT_IN_OBJECT:
            others = ((one.caller, self.facts.symbols.span_of(one.module, one.node).line) for one in kept.more)
            reason += findings.the_same_for([one for one in dict.fromkeys(others) if one != (kept.holder, line)])
        return code, reason

    def _place_received(self, reference: ValueReference) -> bool:
        """
        Record a function that another one of the project is given, or that takes the place of one in a test.

        Return whether it is known what is done with it, or that this is not known.
        """
        facts = self.facts
        replaced = facts.references.replaces(reference)
        if replaced:
            return all(self._is_coroutine(name) for name in replaced)
        if self._is_for_coroutine(reference):
            return True
        given = facts.references.given_to(reference)
        if given is None:
            return False
        if given.handling == "unknown" and self._place_kept_where_given(reference):
            return True
        fate = self._fate_of_given_back(reference) if given.handling == "called" else "lost"
        handling = "awaited" if fate == "used" else "passed" if fate == "unknown" else given.handling
        if handling not in RIGHT and not self._is_told(reference, Kept(handling)):
            is_known = handling not in {"unknown", "passed"}
            reason = findings.HANDLED[handling].format(given.receiver)
            fix = findings.AWAIT_GIVEN.format(given.receiver) if is_known else None
            receiving = {(raw.name, name) for raw, name in facts.references.receiving(reference)}
            if given.handling == "unknown" and not receiving.isdisjoint(self._open_parameters):
                return True  # the call there has the finding
            self.called_there |= receiving
            site, code = _place_of(reference), "CV022" if is_known else "CV011"
            self._record(Blocked(site, reference.function, reference.holder, code, reason, fix=fix), ("value", site))
        return True

    def _is_for_coroutine(self, reference: ValueReference) -> bool:
        """Tell whether a test puts a function in the place of a coroutine of an async session, or of a request."""
        facts, place = self.facts, self.facts.references.place_taken(reference)
        if not isinstance(place, libcst.Attribute):
            return False
        scope = facts.symbols.scope_named(reference.holder, reference.module, reference.span)
        return facts.fixtures.is_request(place, scope) or self._coroutine_outside(place, scope) is not None

    def _place_kept_where_given(self, reference: ValueReference) -> bool:
        """
        Record a function that what gets it keeps in a table, by the calls from there, as in ``bus.on(name, load)``.

        Return whether that says all, and False when it is not known what becomes of the function in some place.
        """
        facts, function = self.facts, reference.function
        places = facts.kept_where_given(reference)
        found = [(self._read_kept(partial(facts.references.kept_by, one.node), function), one) for one in places]
        lost = next((one for one in found if one[0].handling in {*DROPS, "passed"}), None)
        if lost is None:
            return bool(found) and all(kept.handling == "awaited" for kept, _ in found)
        kept, place = lost
        if not self._is_told(reference, kept):
            code, reason = self._why_kept(kept, findings.KEPT_IN_OBJECT, is_new=self._is_new(reference))
            self._note_calls(kept, facts.references.tables.put_in(place.node), function)
            site, fix = _place_of(reference), None if kept.handling == "passed" else findings.AWAIT_ATTRIBUTE
            self._record(Blocked(site, function, reference.holder, code, reason, fix=fix), ("value", site))
        return True

    def _fate_of_given_back(self, reference: ValueReference) -> Fate:
        """
        Return what becomes of a coroutine that what gets the function gives back: ``lost`` when it does not.

        Only code that knows of the coroutine awaits it there, so it is asked for one of an earlier conversion.
        """
        call = None
        if reference.function not in self.converted:
            call = self.facts.references.given_back_by(reference)
        return "lost" if call is None else self.fates.of(call, reference.module, reference.holder)

    def _is_coroutine(self, function: str) -> bool:
        """Tell whether a function of the project or of kwik is a coroutine once the project is converted."""
        facts = self.facts
        is_own = function in self.converted or function in facts.asynchronous
        return is_own or (function not in facts.symbols.functions and facts.manifest.is_coroutine(function))

    def _is_given_by_fixture(self, reference: ValueReference) -> bool:
        """Tell whether a fixture gives a function: the calls of it are known."""
        facts, holder = self.facts, reference.holder
        if (holder, reference.function) not in facts.fixtures.given:
            return False
        call = reference.receiver
        scope = facts.symbols.scope_named(holder, reference.module, reference.span)
        is_bound = call is not None and facts.symbols.resolve(call.func, scope) == names.PARTIAL
        return reference.use == "value" or is_bound

    def _place_in(self, reference: ValueReference, node: libcst.CSTNode) -> CallSite:
        """Return the place of some code beside a reference."""
        return CallSite(reference.module, *astuple(self.facts.symbols.span_of(reference.module, node)))

    def _place_unproven_of_kwik(self) -> None:
        """Record the calls that may run a coroutine of kwik; what they do with one of the project has its edge."""
        facts = self.facts
        sites = {site.node: site for site in facts.graph.code.calls}
        for node, targets in facts.fixtures.unproven.items():
            code = sites[node]
            for target in (name for name in targets if name not in facts.symbols.functions):
                detail, fix = findings.UNPROVEN, facts.fixtures.fix_of_unproven(node, code.module, facts.test_modules)
                if target in names.SESSION_GENERATORS:
                    detail, fix = findings.IS_ITERATED, findings.READ_IT
                elif target in names.OTHER_PARAMETERS:
                    fix = f"{fix}; {findings.TAKES_OTHERS.format(names.OTHER_PARAMETERS[target][1])}"
                self._block(code, target, _at(facts, code), detail=detail, fix=fix)

    def place_passed_on(self) -> None:
        """Record what a fixture gives where nothing says what calls it, or where a call may lead to a coroutine."""
        sites = {site.node: site for site in self.facts.graph.code.calls}
        self._place_unproven_of_kwik()
        for node, functions in self.facts.fixtures.unnamed.items():
            code = sites[node]
            target = next(filter(self._becomes_coroutine, functions), None)
            if target is not None:
                place, (reason, fix) = _at(self.facts, code), findings.OF_ASKED[node in self.facts.fixtures.named]
                self._record(Blocked(place, target, code.caller, "CV011", reason, fix=fix), ("asked", place))
        passed: dict[CallSite, list[ValueReference]] = {}
        reported = {site for site, _ in self.blocked}
        registered = {CallSite(one.module, *astuple(one.span)) for one in self.facts.roots.unfollowed}
        """What registers something that is not followed has its entry there: it asks what that is."""
        for reference in self.facts.fixtures.passed_on:
            calls = [sites[node] for node in self.facts.fixtures.called_there.get(reference.node, ())]
            is_right = bool(calls) and all(self._is_awaited(one) or _at(self.facts, one) in reported for one in calls)
            given = self.facts.references.given_to(reference)
            is_right = is_right or (given is not None and given.handling == "awaited")
            is_right = is_right or self._place_in(reference, reference.call or reference.node) in registered
            is_new = self._becomes_coroutine(reference.function)
            if (is_new or reference.function in self.coroutines) and not is_right:
                is_placed = self._place_passed(reference)
                # Where it is not known what gets it, the run that made it a coroutine function has asked to look.
                if is_new and not is_placed:
                    passed.setdefault(_place_of(reference), []).append(reference)
        for place, references in passed.items():
            # The fixture may be one of several: they have one finding, also for the other places in the function.
            functions = tuple(reference.function for reference in references)
            for function in functions:
                is_in_test = place.module in self.facts.test_modules
                reason = findings.PASSED_ON
                fix = findings.AWAIT_PASSED_ON if is_in_test else findings.AWAIT_VALUE
                blocked = Blocked(place, function, references[0].holder, "CV011", reason, fix=fix)
                # In the application, each place is another call that may drop the coroutine.
                self._record(blocked, ("value", (blocked.holder if is_in_test else place, functions)))

    def _called_families(self) -> set[str]:
        """Return the families, by their first member, of the functions that something in sight calls."""
        facts = self.facts
        called = {
            facts.families.of(use.target)[0]
            for use in facts.uses.uses
            if use.kind == "project" and self._awaits(use.code.owner) and use.holder != use.target
        }
        return called | {
            facts.families.of(edge.callee)[0]
            for edge in facts.graph.edges
            if edge.kind == "unproven" and edge.caller != edge.callee
        }

    def _place_passed(self, reference: ValueReference) -> bool:
        """Record a function where it is given to what is known, and tell whether that is so."""
        facts, function, holder = self.facts, reference.function, reference.holder
        scope = facts.symbols.scope_named(holder, reference.module, reference.span)
        site, is_already = _place_of(reference), not self._is_new(reference)
        if self._is_told_as_whole(holder, site):
            self._record(Blocked(site, function, holder, None, findings.TASK), ("", holder))
        elif is_already and reference.call is not None and runs_given(reference.call, scope, facts.symbols):
            return True  # ``report_calls`` asks what becomes of what it gives, as of any call
        elif is_already and self._is_mapped(reference, scope):
            return True
        elif (reason := consumer_of(reference, facts.symbols)) is not None:
            self._place_callback(site, function, holder, reason)
        elif self._is_managed(reference, scope):
            key = self._key_at(site, reference.node, "CV022", ("holder", holder))
            fix = findings.ENTER_ASYNC if reference.node in self._taken_out else None
            self._record(Blocked(site, function, holder, "CV022", findings.MANAGED, fix=fix), key)
        else:
            return False
        return True

    def _is_mapped(self, reference: ValueReference, scope: Scope) -> bool:
        """Tell whether code awaits what the calls of a function give, as ``gather(*map(partial(load, s), items))``."""
        receiver = reference.receiver
        if receiver is None or self.facts.symbols.resolve(receiver.func, scope) not in names.GIVE_IT_ON:
            return False
        return self.fates.is_used(receiver, reference.module, reference.holder)

    def _place_callback(self, site: CallSite, function: str, holder: str, reason: str) -> None:
        """Record a coroutine that is given to what calls it without awaiting it: in a test, it is the test's."""
        if reason == FINALIZER:
            self._record(Blocked(site, function, holder, "CV030", reason, fix=findings.AFTER_YIELD), ("", holder))
        elif self._is_of_test(site.module, function):
            self.listening |= {(site, function)} if reason == EVENT_HANDLER else set()
            blocked = Blocked(site, function, holder, "CV054", findings.CALLED_BACK, fix=findings.AWAIT_IN_TEST)
            self._record(blocked, self._test_key(holder))
        else:
            self._record(Blocked(site, function, holder, "CV030", reason), ("", holder))

    def leave_replaced(self, analysis: Analysis) -> None:
        """Leave out the listeners of a commit in tests: the special rewrites say what takes the place of each."""
        calls = analysis.listeners.replaced.calls if self.listening else ()
        places = [_at(self.facts, site) for site in self.facts.graph.code.calls if site.node in calls]
        for site, function in self.listening:
            if any(place.has(site) for place in places):
                self.blocked.pop((site, function), None)

    def _is_awaited(self, code: Site[libcst.Call]) -> bool:
        """Tell whether a call is awaited or run by something, now or once the project is converted."""
        site = _at(self.facts, code)
        return code.node in self.facts.graph.code.awaited or site in self.awaited or site in self.run

    def _becomes_coroutine(self, function: str) -> bool:
        """Tell whether a function that a fixture gives becomes a coroutine function: one of kwik does."""
        return function in self.converted or function not in self.facts.symbols.functions

    def place_raised(self) -> None:
        """Record the coroutines that a test gives to ``pytest.raises``, or calls in a lambda there."""
        for raised in find_raised(self.facts.graph.code, self.facts.symbols):
            code, function = raised.site, raised.function
            calls = [one for one in self.facts.graph.code.calls if function in one.within]
            calls = [one for one in calls if not self.fates.is_used(one.node, code.module, code.caller)]
            named = [(_at(self.facts, one), one.node.func, one.scope) for one in calls]
            if not isinstance(function, libcst.Lambda):
                span = self.facts.symbols.span_of(code.module, function)
                named = [(CallSite(code.module, *astuple(span)), function, code.scope)]
            found, reason, key = self._finding(code.owner, code.caller, None, module=code.module)
            fix = findings.WRITE_WITH.format(raised.instead)
            if found == "CV022":
                reason, key = findings.CALLED_BY.format(code_of(code.node.func)), ("value", _at(self.facts, code))
                fix += "" if self._awaits(code.owner) else findings.IN_ASYNC_TEST
            else:
                fix = f"{findings.fix_test(code.caller, self.facts.symbols)}; and {fix}"
            for site, expression, scope in named:
                for target in self._coroutines_behind(expression, scope) or self._raised_from_table(raised):
                    self._record(Blocked(site, target, code.caller, found, reason, fix=fix), key)

    def _raised_from_table(self, raised: Raised) -> list[str]:
        """Return the coroutine functions that a test takes from a table for such a call, as from ``parametrize``."""
        if not isinstance(raised.function, libcst.Name | libcst.Subscript):
            return []
        tables = self.facts.references.tables
        references = [one for one in self.facts.graph.references if self._is_coroutine(one.function)]
        given = [one for one in references if any(raised.site.node is call for call, _ in tables.given_to(one.node))]
        self.raised |= {one.node for one in given}
        return [one.function for one in given]

    def _coroutines_behind(self, expression: libcst.BaseExpression, scope: Scope) -> list[str]:
        """Return the coroutine functions that an expression in a test may be."""
        facts = self.facts
        if (outside := self._coroutine_outside(expression, scope)) is not None:
            return [outside]
        if facts.fixtures.is_request(expression, scope) and isinstance(expression, libcst.Attribute):
            return [f"{names.KWIK_CLIENT}.{expression.attr.value}"]
        things = facts.fixtures.things(expression, scope)
        found = [one.name for one in things if one.kind == "function" and self._is_coroutine(one.name)]
        return found or [one.name.partition(" ")[0] for one in things if one.kind == "fixture"]  # a factory of kwik

    def place_finalizers(self) -> None:
        """Record the methods of kwik and of async sessions that pytest calls when a test is over."""
        for given, code in self.finalizers.items():
            is_bound = (
                isinstance(given, libcst.Call) and self.facts.symbols.resolve(given.func, code.scope) == names.PARTIAL
            )
            target = self._coroutine_outside(given.args[0].value if is_bound and given.args else given, code.scope)
            if target is not None:
                self._place_callback(_at(self.facts, code), target, code.caller, FINALIZER)

    def _coroutine_outside(self, function: libcst.BaseExpression, scope: Scope) -> str | None:
        """Return the coroutine of kwik, or of an async session, that an expression names."""
        symbols = self.facts.symbols
        name = symbols.resolve(function, scope) or ""
        if symbols.manifest.is_coroutine(name):
            return name
        if not isinstance(function, libcst.Attribute):
            return None
        value = symbols.origins.value(function.value, scope)
        needs = self.facts.uses.sites_of(value)
        is_async = needs <= self.rewritten if needs else self._has_async_session(symbols.function_of.get(scope))
        if value.state != State.ASYNC or not is_async:
            return None
        return awaitable_name(function.attr.value, value.kind, symbols, is_entered=False)

    def place_fakes(self) -> None:
        """
        Record the methods that stay sync in the place of one that is converted, or was so before.

        The conversion takes the whole family, so these are methods of tests, and those that were written since.
        """
        facts = self.facts
        for name in sorted(facts.families.members):
            info = facts.symbols.functions[name]
            is_left = (
                name in self.converted or name in facts.asynchronous or any(name == u.function for u in facts.unfit)
            )
            is_test = facts.is_test_code(name)
            others = [m for m in facts.families.of(name) if m in self.coroutines and not facts.is_test_code(m)]
            if is_left or not others or self._gives_awaitable(name):
                continue
            is_told = name in self.final.stays or any(
                self._is_coroutine(u.target) for u in facts.by_holder.get(name, ())
            )
            if not is_test and (is_told or self._is_stub(name)):
                continue  # what keeps it sync, or a coroutine that it calls, has a finding of its own
            site = CallSite(info.module, *astuple(info.span))
            target = next((m for m in others if name in facts.graph.overrides.get(m, ())), others[0])
            code, key = ("CV054", "test") if is_test else ("CV011", "place")
            self._record(Blocked(site, target, name, code, findings.FAKED, fix=findings.FAKE_ASYNC), (key, name))

    def _is_stub(self, function: str) -> bool:
        """Tell whether each definition of a method is only there for others to take its place."""
        symbols = self.facts.symbols
        return all(is_stub(raw, symbols) for raw in symbols.definitions_of(function))

    def _gives_awaitable(self, function: str) -> bool:
        """Tell whether a plain function returns a coroutine, as one that is awaited may."""
        facts = self.facts
        for raw in facts.symbols.definitions_of(function):
            returns = raw.node.returns
            if returns is not None and names.AWAITABLES & facts.symbols.classes_in(returns.annotation, raw.outer):
                return True
            for value in facts.uses.held.returned(raw):
                use = facts.awaitable.get(value)
                name = facts.symbols.resolve(value.func, raw.scope) if isinstance(value, libcst.Call) else None
                if (use is not None and self._is_coroutine(use.target)) or (name or "").startswith("asyncio."):
                    return True
        return False

    def _place_decorated(self, name: str, called: set[str], *, is_registered: bool) -> None:
        """
        Record a function that only a decorator may call.

        A decorator of the project that has a wrapper for coroutines is right, and one that keeps the function, or whose
        wrapper calls it, has its own finding. None of that says anything of the decorator of a library above it.
        """
        facts, info = self.facts, self.facts.symbols.functions[name]
        is_open = facts.families.of(name)[0] in called or facts.uses.decorators.give_coroutine(info)
        # A fixture outside the tests is a registration that was not followed.
        if not self._is_unrooted(name) or is_open or info.pytest_role is not None:
            return
        if name not in self.converted and (facts.is_test_code(name) or info.is_generator):
            return
        decorators = (site for site, one in facts.graph.code.decorators if one.name == name)
        if self._registered and any(_at(facts, site) in self._registered for site in decorators):
            return
        if any(
            self._is_lost(name, site, is_registered=is_registered) for site in facts.uses.decorators.of(info).unknown
        ):
            site = CallSite(info.module, *astuple(info.span))
            code = _unseen(is_new=name in self.converted)
            self._record(Blocked(site, name, name, code, findings.UNDER_DECORATOR), ("value", name))

    def _is_lost(self, name: str, decorator: Site[libcst.BaseExpression], *, is_registered: bool) -> bool:
        """Tell whether nothing else says what a decorator that is not known does with a function."""
        made = self.facts.graph.made_by.get(decorator.node, ())
        if made or not self.facts.uses.decorators.is_outside(decorator):
            has_finding = any((name, one) in self.in_wrappers for one in made)
            return not is_registered and not has_finding and self.facts.asynchronous.isdisjoint(made)
        return not self.hidden.is_behind(decorator.node, decorator.scope)

    def place_commands(self) -> None:
        """Record the coroutine functions that ``typer`` or ``click`` calls as a command, also those that were one."""
        facts = self.facts
        for name, library in self.commands.items():
            if self._is_coroutine(name) and not facts.is_test_code(name):
                info = facts.symbols.functions[name]
                site, reason = CallSite(info.module, *astuple(info.span)), CALLS_COMMAND.format(library)
                fix = start_of_command(facts, info, library)
                self._record(Blocked(site, name, name, "CV022", reason, fix=fix), ("script", name))

    def place_entry_points(self) -> None:
        """Record the converted functions that a script or entry point of the project starts."""
        for name in entry_points(self.facts):
            if name in self.coroutines and self._is_unrooted(name):
                info = self.facts.symbols.functions[name]
                site = CallSite(info.module, *astuple(info.span))
                fix = start_of_entry_point(self.facts, info)
                self._record(Blocked(site, name, name, "CV022", findings.ENTRY_POINT, fix=fix), ("script", name))

    def _is_unrooted(self, function: str) -> bool:
        reasons = set(self.facts.roots.async_reasons.get(function, ()))
        return reasons <= {ALREADY_ASYNC} and function not in self.facts.forced

    def _is_managed(self, reference: ValueReference, scope: Scope) -> bool:
        """Tell whether ``contextmanager(...)`` is called with a generator, which it needs to be a sync one."""
        info = self.facts.symbols.functions.get(reference.function)
        is_manager = reference.call is not None and self._makes_manager(reference.call, scope)
        return is_manager and info is not None and info.is_generator

    def _makes_manager(self, call: libcst.Call, scope: Scope) -> bool:
        return self.facts.symbols.resolve(call.func, scope) == names.CONTEXT_MANAGER

    def place_read_by_name(self) -> None:
        """
        Record the coroutines that code may find by a name which is made when it runs, where nothing awaits them.

        Those are the ones that nothing else calls, as long as nobody has said what does, and any other of which a call
        in sight drops the coroutine. Code that asks whether it has one is right. Of functions that nothing calls or
        finds, nothing is said: they may have no use.
        """
        facts, uncalled = self.facts, {*self.uncalled()}
        for name in sorted(self.coroutines):
            site = facts.read_by_name.place_of(name) if name in uncalled else None
            dropped = (
                read.site
                for call, read in facts.read_by_name.calls_of(name).items()
                if self._is_lost_by_name(call, name)
            )
            site = next(dropped, site)
            if site is not None and site.caller not in self.unseen.asking and site.caller not in facts.in_task:
                blocked = Blocked(_at(facts, site), name, site.caller, "CV011", findings.BY_NAME)
                self._record(blocked, ("by name", (_at(facts, site), name.rpartition(".")[0])))

    def _is_lost_by_name(self, call: Site[libcst.Call], function: str) -> bool:
        """
        Tell whether nothing awaits the coroutine of a function that a call finds by a name.

        When somebody has said that what calls the function awaits it, only a call in sight that drops it counts. So
        does a function that gives it back to one that is a coroutine itself, or that the framework calls.
        """
        facts, fate = self.facts, self._fate_at(call)
        last = self.fates.given_back_by(call.node, call.module, call.caller) if fate == "returned" else set()
        is_awaited_once = any(self._is_coroutine(name) or facts.is_last(name) for name in last)
        return fate == "lost" or is_awaited_once or (fate != "used" and self._is_unrooted(function))

    def uncalled(self) -> tuple[str, ...]:
        """Return the converted functions that nothing in sight leads to."""
        graph = self.facts.graph
        known = {edge.callee for edge in graph.edges if edge.caller != edge.callee}
        known |= {reference.function for reference in graph.references}
        known |= {function for _, function in self.facts.fixtures.given}
        known |= {blocked.target for blocked, _ in self.blocked.values()}
        unrooted = filter(self._is_unrooted, sorted(self.converted))
        return tuple(name for name in unrooted if known.isdisjoint(self.facts.families.of(name)))

    # -- findings ----------------------------------------------------------------------------------------------

    def _find_managers(self) -> dict[str, CallSite]:
        """Return the context managers of the project that make a session, with their place."""
        facts, functions = self.facts, self.facts.symbols.functions
        makes = {factory.code.caller for factory in facts.uses.factories.values()}
        return {
            name: CallSite(functions[name].module, *astuple(functions[name].span))
            for name, reason in facts.sync_only.items()
            if reason == GENERATOR and name in makes and names.CONTEXT_MANAGER in functions[name].decorators
        }

    def _join_managers(self) -> None:
        """Make one finding of a context manager of the project and of all that is done with its session."""
        facts, managers = self.facts, self.managers
        for key, (item, group) in list(self.blocked.items()):
            holder = item.holder
            if item.cause is not None and item.cause in facts.uses.factories:
                holder = facts.uses.factories[item.cause].code.caller
            if holder not in managers or item.code != "CV030" or item.within is not None:
                continue
            self.blocked[key] = replace(item, cause=managers[holder], reason=findings.MANAGES), group
            whole = Blocked(managers[holder], holder, holder, "CV030", findings.MANAGES, fix=findings.MANAGE_ASYNC)
            self._record(whole, group)

    def _join_entered(self) -> None:
        """
        Make one finding of a ``with`` in code that cannot await, and of what is done with the object that it gives.

        In other code all of it has one finding anyway.
        """
        items = [item for item, _ in self.blocked.values() if item.code == "CV030" and item.within is None]
        left = {item.site: item.cause or item.site for item in items}
        facts = self.facts
        for use in facts.uses.uses if left else ():
            item, group = self.blocked.get((use.site, use.target), (None, None))
            if item is None or item.code not in {"CV011", "CV030"} or item.cause is not None or item.within is not None:
                continue
            places = [_place_at(facts, node, scope) for node, scope in self._entered_for(use.code)]
            cause = next((left[site] for site in places if site in left and site != use.site), None)
            if cause is not None:
                self.blocked[use.site, use.target] = replace(item, code="CV030", cause=cause), group

    def _entered_for(self, site: Site[libcst.BaseExpression]) -> list[tuple[libcst.BaseExpression, Scope]]:
        """Return what the ``with`` enter that alone give the object of which a call uses a method."""
        node: libcst.BaseExpression = site.node
        while isinstance(node, libcst.Call | libcst.Attribute):
            node = node.func if isinstance(node, libcst.Call) else node.value
        if not isinstance(node, libcst.Name):
            return []
        _, bindings = self.facts.symbols.possible_bindings(node.value, site.scope)
        entered = [(binding.context, binding.scope) for binding in bindings if isinstance(binding, Entered)]
        return entered if len(entered) == len(bindings) else []

    def _join_wrappers(self) -> None:
        """Make one finding of a wrapper and of all that it does with a session."""
        first: dict[str, CallSite] = {}
        for blocked, key in self.blocked.values():
            if key[0] == "wrapper" and blocked.code is not None:
                first[blocked.holder] = min(blocked.site, first.get(blocked.holder, blocked.site))
        for key, (item, _) in list(self.blocked.items()):
            cause = first.get(item.holder)
            if cause is not None and item.site != cause and item.within is None:
                reason = findings.IN_WRAPPER.format(item.holder)
                self.blocked[key] = (
                    replace(item, code="CV022", cause=cause, reason=reason, fix=None),
                    ("wrapper", item.holder),
                )

    def _join_shared(self) -> None:
        """
        Make one finding of an engine that both sides share and of what is made of it in the same place.

        In code that cannot await, only an engine of its own helps, for all else that is done there with it as well: the
        finding of the engine stays. Elsewhere what is made of it has one that says so.
        """
        items = [(item, key) for item, key in self.blocked.values() if item.code is not None and item.cause is None]
        for shared, own in items:
            if shared.reason != findings.SHARED:
                continue
            around = [(item, key) for item, key in items if item is not shared and item.site.has(shared.site)]
            is_alone = shared.code not in findings.MADE_HERE  # an entry for each place, whatever its key is
            is_covered = any(item.code in findings.MADE_HERE if is_alone else key != own for item, key in around)
            if is_covered:
                del self.blocked[shared.site, shared.target]
            if is_alone:
                self._join_uses_of_shared(shared, set() if is_covered else {item.site for item, _ in around})

    def _join_uses_of_shared(self, shared: Blocked, around: set[CallSite]) -> None:
        """
        Say of what code that cannot await does with a shared engine what is said of the engine.

        What is ``around`` it has the same finding, and each further use one of its own. A coroutine stays one whatever
        engine it is given, and so does a call of a session that the caller gives.
        """
        facts, places = self.facts, self.facts.shares[shared.holder]
        uses = facts.by_holder.get(shared.holder, ())
        others = {use.site for use in uses if use.kind == "session" and not use.needs}
        engines = frozenset().union(*(place.factories for place in places))
        given = {site for site, factory in facts.uses.factories.items() if not engines.isdisjoint(factory.needs)}
        given |= {use.site for use in uses if not engines.isdisjoint(use.needs)}
        for key, (item, group) in list(self.blocked.items()):
            if item is shared or item.site in others or self._is_coroutine(item.target):
                continue
            if item.site in around:
                self.blocked[key] = replace(item, cause=shared.site), group
            elif (item.code, item.holder, item.cause) == ("CV030", shared.holder, None) and (
                item.site in given or any(item.site.has(place.site) for place in places)
            ):
                self.blocked[key] = replace(item, fix=findings.OWN_SYNC), group

    def findings(self) -> tuple[tuple[Blocked, ...], tuple[Entry, ...]]:
        """Return what is not awaited, each with the entry that covers it, and all entries."""
        self._join_managers()
        self._join_wrappers()
        self._join_shared()
        self._join_entered()
        report = findings.Findings(self.facts)
        by_key: dict[Key, list[Blocked]] = {}
        for blocked, key in self.blocked.values():
            if blocked.code in findings.MADE_HERE:
                for one in _keys(key):
                    by_key.setdefault(one, []).append(blocked)
        for name in self.split:
            by_key.setdefault(self._family_key("CV020", name), [])
        for name in self._reaching_from_outside() - self.split.keys():
            by_key.setdefault(("external", (name,)), [])
        made = {}
        for key, items in by_key.items():
            path: list[str] = []
            if key[0] == "external":
                path, items = self._behind(key[1][0], items)  # type: ignore[index]  # noqa: PLW2901
                if not items:
                    continue
            made[key] = report.entry_for(key, sorted(items, key=_place), self.split, path)
        blocked = [
            replace(item, entry=made.get(_keys(key)[0]) if item.cause is None else None)
            for item, key in self.blocked.values()
        ]
        others = [*report.unfollowed(), *report.missing_parameters(), *report.unfit(), *report.hidden()]
        others += [*report.incomplete_stores(), *report.unlisted_fields()]
        if self.final.running:
            passed = report.factories_as_values(self._stays)
            self.passed_factories = frozenset(passed)
            others += passed.values()
        return tuple(sorted(blocked, key=_place)), tuple(sorted({*made.values(), *others}))

    def _behind(self, method: str, items: list[Blocked]) -> tuple[list[str], list[Blocked]]:
        """
        Return the functions through which a method that a library calls reaches ``items``, and these.

        Without ``items``, which have the method as their only root, they are those of the nearest function that has
        some. There may be none: what the method calls would be converted for others, and has no coroutine for it.
        """
        by_holder: dict[str, list[Blocked]] = {}
        for item, _ in self.blocked.values():
            by_holder.setdefault(item.holder, []).append(item)
        wanted = {item.holder for item in items} - set(self.facts.families.of(method))
        before: dict[str, str] = {method: ""}
        path: dict[str, None] = {}
        level = [method]
        while level and (wanted or not items):
            following: list[str] = []
            for name in level:
                for callee in sorted(set(self.facts.called.get(name, ())) - before.keys()):
                    before[callee] = name
                    following.append(callee)
                    if callee in wanted or (not items and callee in by_holder):
                        items = items or by_holder[callee]
                        wanted.discard(callee)
                        way = [callee]
                        while (caller := before[way[-1]]) != method:
                            way.append(caller)
                        path |= dict.fromkeys(reversed(way))
            level = following
        return list(path), items

    def _reaching_from_outside(self) -> set[str]:
        """Return the methods a library calls that lead to a coroutine through functions they keep sync."""
        facts = self.facts
        external = {
            name
            for name in facts.kept
            if (stay := own_stay(facts, name, {})) is not None
            and stay.kind == "external"
            and facts.symbols.functions[name].module not in facts.test_modules
        }
        used = {(edge.caller, edge.callee) for edge in facts.graph.edges}
        used |= {(ref.holder, ref.function) for ref in facts.graph.references if ref.function in facts.roots.helpers}
        return {caller for caller, callee in used if caller in external and callee in self.wanted}

    def sync_tests(self) -> dict[str, tuple[str, ...]]:
        """Return the tests that are reported because they stay sync, with what they use."""
        found: dict[str, set[str]] = {}
        for item, _ in self.blocked.values():
            if item.code == "CV054":
                found.setdefault(self.facts.left_with(item.holder), set()).add(item.target)
        return {name: tuple(sorted(targets)) for name, targets in sorted(found.items())}

    # -- annotations -------------------------------------------------------------------------------------------

    def annotations(self) -> Annotations:
        """Return what finds the annotations that change."""
        facts, running = self.facts, self.final.running
        # The sync variant of a decorator runs around a function that has nothing to await, with what that is given.
        stay = running - self.converted - facts.asynchronous - facts.pinned.keys()
        variants = {variant for name in stay for variant in facts.idle.get(name, ())}
        return Annotations(
            facts,
            running=running | variants,
            converted=self.converted,
            rewritten=self.rewritten,
            reported=self._to_edit() | self._to_edit_before(),
            always=self.always,
            elsewhere=self.reader.elsewhere - running,
        )

    def place_models(self, annotations: Annotations) -> None:
        """Record the tests that give a model of the application a sync session, and the models that get both kinds."""
        for site, cls, holder in annotations.refused():
            self._record(Blocked(site, cls, holder, "CV054", findings.MODEL_GIVEN_SYNC), self._test_key(holder))
        for cls, attribute, first, other in annotations.divided():
            info = self.facts.symbols.classes[cls]
            site, reason = CallSite(info.module, *astuple(info.span)), findings.DIVIDED.format(attribute, first, other)
            self._record(Blocked(site, attribute, cls, "CV020", reason, fix=findings.EITHER_KIND), ("model", cls))

    def _to_edit(self) -> set[str]:
        """
        Return the functions, classes and modules whose own code a finding asks to change.

        What another place is the cause of is reported there, and one that only names a function, which is converted,
        has nothing to change: the finding is about the function. Nor has one that gives a coroutine to other code.
        """
        return {
            blocked.holder
            for blocked, key in self.blocked.values()
            if blocked.cause is None
            and key[0] not in {"again", "by name", "lambda", "lost", "parameter", "read", "registry", "table", "value"}
        }

    def _to_edit_before(self) -> set[str]:
        """
        Return those that the findings of the last run were in, when the project was converted by one.

        What is ``async def`` already is taken as it is, and nothing is reported where it is used in vain. It was if it
        has been so since that run, which left the code around it then: so do the next ones, by the same rules.
        """
        before = copy(self)
        before.converted = before.coroutines = self.converted | self.facts.asynchronous
        before.awaited, before.entered, before.run, before.loops, before.offloaded = {}, {}, {}, {}, {}
        before.blocked = {}
        before.place_calls(with_values=False)
        return before._to_edit()  # noqa: SLF001


def _keys(key: Key) -> list[Key]:
    """Return the keys of the findings that one stands for: one for each method that a library calls."""
    return [(key[0], (name,)) for name in key[1]] if key[0] == "external" else [key]  # type: ignore[attr-defined]


def _name_of(decorator: Site[libcst.BaseExpression], symbols: SymbolIndex) -> str:
    """Return the name of a decorator, without the arguments of a call, or its source when it has none."""
    node = decorator.node.func if isinstance(decorator.node, libcst.Call) else decorator.node
    return symbols.resolve(node, decorator.scope) or code_of(node)


def _unseen(*, is_new: bool) -> str:
    """Return the code for a function that nothing in sight calls: when it was one before, its caller may know."""
    return "CV022" if is_new else "CV011"


def _at(facts: Facts, site: Site[libcst.CSTNode]) -> CallSite:
    return CallSite(site.module, *astuple(facts.symbols.span_of(site.module, site.anchor)))


def _place_at(facts: Facts, node: libcst.CSTNode, scope: Scope) -> CallSite:
    return CallSite(scope.module, *astuple(facts.symbols.span_of(scope.module, node)))


def _at_edge(edge: CallEdge) -> CallSite:
    return CallSite(edge.module, *astuple(edge.span))


def _place_of(reference: ValueReference) -> CallSite:
    return CallSite(reference.module, *astuple(reference.span))


def _is_default(reference: ValueReference) -> bool:
    """Tell whether a function is what ``TABLE.get(key, load)`` gives when the table has no such item."""
    match reference.call:
        case libcst.Call(func=libcst.Attribute(attr=libcst.Name(value=method))) as call if method in names.WITH_DEFAULT:
            return argument(call, 1) is reference.node
    return False


def _place(blocked: Blocked) -> tuple[CallSite, str]:
    return blocked.site, blocked.target
