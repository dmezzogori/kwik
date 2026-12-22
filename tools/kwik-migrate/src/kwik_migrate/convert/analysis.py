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
  a session that is sync for certain. It does not go through forced functions nor through those that are ``async def``
  already, whose body runs in an event loop. Its functions are pinned. It is found before anything is converted, so a
  pinned function never becomes a coroutine, and a forced one is never pinned.
- the functions that stay sync because of what they are (``contexts``), the tasks of Celery (``tasks``) and those that
  work on a sync connection.

A family with a member in one of the last two sets stays sync as a whole, unless it is forced.

**The rules**, for a set of factories of sessions that are taken as rewritten:

1. A forced function is converted.
2. A function runs in the event loop when an async root, a converted function or an ``async def`` leads to it, not
   counting the calls that pass a sync session or go through ``run_sync``.
3. A function that may be converted is, when code directly in its body calls a coroutine of kwik or a converted
   function; or awaits or enters a session, provided it runs in the event loop and the factories of the session are
   rewritten; or calls ``asyncio.run``, provided ``async def`` code runs it with no thread between, where that fails.
4. When a method is converted, so is its family.

They only add functions, so they have a least result, the same in whatever order they are applied.

**The factories.** At first every factory counts as rewritten. One fails when it is not in a function that is converted
or ``async def`` already, nor in one that only makes the object (it returns or yields it, and has no use of it that must
be awaited), nor at the level of a module or class; when code on the side of a sync root reads what it makes; or when a
factory it is given fails. The rules are then applied again from nothing without the failed ones. A factory fails once
and more conversions never make one fail, so this ends, with the largest set of factories that is consistent. Of
these, the ones that a session of async code comes from are rewritten, with all they depend on and all that depends on
them.

**Twice.** Everything is done once as if the sync side pinned nothing. What is converted then and not with the pins was
kept sync by them: such a function that an async root leads to, other than a test, has to be split by hand.

Each use of a coroutine that is not awaited is a ``Blocked`` with the code of the finding that covers it. The entries of
``CV011``, ``CV020``, ``CV022``, ``CV026`` and ``CV031`` are made here; those of the other codes are made later from
the same data.
"""

from __future__ import annotations

from dataclasses import astuple, dataclass, field, replace
from typing import TYPE_CHECKING, Protocol

import libcst

from kwik_migrate.convert import findings, names
from kwik_migrate.convert.contexts import CALLBACK, RUN_SYNC, consumer_of
from kwik_migrate.convert.fixpoint import Facts, nearest, own_stay, solve
from kwik_migrate.convert.resolve import is_transparent
from kwik_migrate.convert.roots import ALREADY_ASYNC, FIXTURE, TEST
from kwik_migrate.convert.symbols import FunctionInfo
from kwik_migrate.convert.untyped import UntypedReader
from kwik_migrate.convert.uses import CallSite, direct_offload

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from kwik_migrate.convert.calls import ValueReference
    from kwik_migrate.convert.config import Config
    from kwik_migrate.convert.fixpoint import Solution
    from kwik_migrate.convert.manifest import Manifest
    from kwik_migrate.convert.roots import Roots
    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.convert.symbols import ClassInfo, SymbolIndex
    from kwik_migrate.convert.tasks import Task
    from kwik_migrate.convert.uses import Factory, Use
    from kwik_migrate.report import Entry

__all__ = ["Analysis", "Blocked", "CallSite", "FixtureCalls", "analyse", "extend_with_fixtures"]


@dataclass(frozen=True)
class Blocked:
    """
    A place where a coroutine is called, or a session is used or made, that is left as it is.

    ``code`` is that of the finding that covers it: ``entry`` when it is made here, and None when a later rule makes it
    from this data (``CV010``, ``CV030``, ``CV034``). Without a code nothing is reported: the ``holder`` is a task of
    Celery, which has findings of its own, or works on a sync connection. ``within`` is the lambda or generator
    expression that cannot await. ``cause`` is the call of a factory that is not rewritten, for a session that
    therefore stays sync.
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


@dataclass(frozen=True)
class Analysis:
    """What the conversion changes in a project, and what it leaves."""

    to_async: frozenset[str]
    """The functions that become ``async def``, every definition of each name; none of them is one already."""
    forced: frozenset[str]
    """Those of them that kwik awaits, with their families."""
    await_sites: dict[CallSite, str]
    """The calls that get an ``await``, with what they call. None of them is awaited already."""
    enter_sites: dict[CallSite, str]
    """What a plain ``with`` enters and ``async with`` has to enter, with the method, context manager or class."""
    run_sites: dict[CallSite, str]
    """The calls whose coroutine is given to what runs it, as in ``asyncio.run(load())``: they get no ``await``."""
    loop_sites: dict[CallSite, str]
    """The calls of ``asyncio.run`` in converted functions, which an ``await`` of what they are given replaces."""
    offload_sites: dict[CallSite, str]
    """The calls that run a converted function in a thread, which a call of the function replaces."""
    factory_sites: dict[CallSite, str]
    """The calls of factories of kwik that become calls of their async counterpart, in any function or module."""
    split_needed: dict[str, tuple[str, str]]
    """The functions that both sides need: each with an async root and a sync root that lead to it."""
    sync_only: dict[str, str]
    """The functions that cannot await because of what they are, with the reason."""
    pinned: dict[str, str]
    """The functions of the sync side, each with the root it is reached from."""
    in_event_loop: frozenset[str]
    """The functions that run in the event loop once the project is converted, converted or not; none is pinned."""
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
    blocked: tuple[Blocked, ...]
    """What is not awaited although it is a coroutine, in the order of the source."""
    entries: tuple[Entry, ...]
    """The findings made here, in their order."""
    facts: Facts = field(repr=False, compare=False)
    """What the analysis was made from."""


class FixtureCalls(Protocol):
    """What the graph of the fixtures adds: the calls of functions that fixtures give."""

    @property
    def calls(self) -> Mapping[libcst.Call, str]:
        """
        Return the calls in tests and fixtures whose callee is the value of a fixture, by the node of the index.

        Each has the function of the project that the fixture returns, as in
        ``tests.conftest.make_book.<locals>._make``, or the name of a fixture of kwik whose value is an async callable.
        """
        ...


def analyse(symbols: SymbolIndex, roots: Roots, config: Config, manifest: Manifest) -> Analysis:
    """Decide what the conversion of a project changes."""
    return _analyse(Facts(symbols, roots, config, manifest, {}))


def extend_with_fixtures(analysis: Analysis, graph: FixtureCalls) -> Analysis:
    """
    Return the analysis with the calls that only the graph of the fixtures explains.

    Such a call is one more use, with the rules of all others: it gives a coroutine when the function is converted,
    which may convert the test or fixture around it and, through its other callers, what calls that. The whole analysis
    is made again, so the result replaces the first one, its entries included, and does not depend on the order of the
    calls. It converts everything ``analysis`` does. A fixture that is requested, and not called, is not a use: whether
    a test can request an async fixture is for the caller to decide.
    """
    facts = analysis.facts
    return _analyse(Facts(facts.symbols, facts.roots, facts.config, facts.manifest, graph.calls))


def _analyse(facts: Facts) -> Analysis:
    outcome = _Outcome(facts, solve(facts, with_pins=True), solve(facts, with_pins=False))
    outcome.place_factories()
    outcome.place_uses()
    outcome.place_edges()
    outcome.place_untyped()
    outcome.place_references()
    blocked, entries = outcome.findings()
    return Analysis(
        to_async=outcome.converted,
        forced=facts.forced,
        await_sites=_in_order(outcome.awaited),
        enter_sites=_in_order(outcome.entered),
        run_sites=_in_order(outcome.run),
        loop_sites=_in_order(outcome.loops),
        offload_sites=_in_order(outcome.offloaded),
        factory_sites={site: facts.uses.factories[site].name for site in sorted(outcome.rewritten)},
        split_needed=dict(sorted(outcome.split.items())),
        sync_only=facts.sync_only,
        pinned=dict(sorted(facts.pinned.items())),
        in_event_loop=outcome.final.running - facts.pinned.keys(),
        in_async_code=outcome.final.inside,
        excluded=facts.excluded,
        tasks=facts.tasks,
        stores=facts.stores,
        uncalled=outcome.uncalled(),
        blocked=blocked,
        entries=entries,
        facts=facts,
    )


def _in_order(sites: Mapping[CallSite, str]) -> dict[CallSite, str]:
    return dict(sorted(sites.items()))


Key = tuple[str, object]


class _Outcome:
    """Decides, for one conversion, what becomes of every use, factory and reference."""

    def __init__(self, facts: Facts, final: Solution, unpinned: Solution) -> None:
        self.facts = facts
        self.final = final
        self.converted = final.converted
        self.wanted = unpinned.converted - final.converted
        """What the sync side keeps from being converted, directly or through its callees."""
        self.awaited: dict[CallSite, str] = {}
        self.entered: dict[CallSite, str] = {}
        self.run: dict[CallSite, str] = {}
        self.loops: dict[CallSite, str] = {}
        self.offloaded: dict[CallSite, str] = {}
        self.blocked: dict[tuple[CallSite, str], tuple[Blocked, Key]] = {}
        """With each, what stands for its finding: all that have the same key are covered by one entry."""
        self.causes: dict[CallSite, tuple[Blocked, Key]] = {}
        """The factories that stay sync."""
        self.async_labels = self._async_labels()
        self.split = self._find_split()
        self.demanded, needed = self._find_demanded()
        self.rewritten = self._find_rewritten(needed)

    # -- which side --------------------------------------------------------------------------------------------

    def _awaits(self, owner: FunctionInfo | ClassInfo | None) -> bool:
        """Tell whether the body of a function may have an ``await`` once the project is converted."""
        if not isinstance(owner, FunctionInfo) or owner.name in self.facts.kept:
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
            return facts.symbols.functions[name].module not in facts.test_modules

        def labels(starts: Iterable[str]) -> dict[str, str]:
            named = {name: name for name in starts if is_start(name)}
            return nearest(named, facts.leads_to, without=facts.apart)

        others = labels(self.converted)
        return others | labels((*facts.loop_starts, *facts.forced))

    def _find_split(self) -> dict[str, tuple[str, str]]:
        """Return the functions that both sides need, each with its root on either side."""
        facts, found = self.facts, {}
        for name in self.wanted:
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
            if frozenset() in facts.session_needs.get(name, ()) and (is_registered or others):
                found[name] = (name if is_registered else min(others), facts.pinned.get(name, name))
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
        for use in self.facts.uses.uses:
            owner = use.code.owner
            if use.is_untold or use.place == "run_sync" or not self._runs_async(owner):
                continue
            is_coroutine = use.kind == "kwik" or (use.kind == "project" and use.target in self.converted)
            sites = use.needs if use.kind == "session" else use.passes if is_coroutine else frozenset()
            for site in sites:
                found[site] = min(use.holder, found.get(site, use.holder))
            stuck = sites & failed
            needed |= sites - stuck - {need for site in stuck if site in factories for need in factories[site].needs}
        return found, needed

    def _find_rewritten(self, needed: set[CallSite]) -> frozenset[CallSite]:
        """Return the ``needed`` factories with all they depend on, and all that depends on them."""
        found: set[CallSite] = set()
        pending = list(needed)
        while pending:
            site = pending.pop()
            if site not in found and site in self.facts.uses.factories:
                found.add(site)
                pending += self.facts.uses.factories[site].needs
                pending += [other for other in self.facts.dependents.get(site, ()) if other not in self.final.failed]
        return frozenset(found)

    def place_factories(self) -> None:
        """Record the factories that stay sync although async code uses what they make, or what they are given."""
        facts = self.facts
        for site, factory in facts.uses.factories.items():
            if site not in self.final.failed or factory.needs & self.final.failed:
                continue  # it is as it has to be, or only fails with one that is reported
            is_cause = site in self.demanded
            if is_cause and site in facts.failing:
                self._block_shared(factory, facts.failing[site])
            elif is_cause:
                self._block(factory.code, factory.name, site, detail=findings.SESSION_FOR.format(self.demanded[site]))
            elif not factory.needs.isdisjoint(self.rewritten):
                self._block(factory.code, factory.name, site, detail=findings.GIVEN_ASYNC)
        self.causes = {site: item for (site, _), item in self.blocked.items()}

    def _block_shared(self, factory: Factory, label: str) -> None:
        """Record a factory that a sync root keeps sync."""
        user = self.demanded[factory.site]
        reason = findings.SHARED_FACTORY.format(self.async_labels.get(user, user), label)
        key = ("factory", factory.site)
        if factory.code.caller in self.split:
            key = self._family_key("CV020", factory.code.caller)
        self._record(Blocked(factory.site, factory.name, factory.code.caller, "CV020", reason), key)

    # -- uses --------------------------------------------------------------------------------------------------

    def place_uses(self) -> None:
        """Decide for each use whether it is awaited, run by something else, or left and why."""
        facts = self.facts
        for use in facts.uses.uses:
            owner = use.code.owner
            if use.is_done or (use.place == "run_sync" and use.kind == "session"):
                continue
            if use.kind == "session" and use.holder in self.split and not (use.needs and self._awaits(owner)):
                self._block(use.code, use.target, use.site)
                continue
            if use.kind == "session" and use.needs & self.final.failed:
                self._leave(use)
                continue
            if not self._gives_coroutine(use):
                continue
            if use.is_untold:
                self._block(use.code, use.target, use.site, use=use, detail=findings.UNTOLD, fix=findings.ANNOTATE)
                continue
            is_generator = use.kind == "project" and facts.symbols.functions[use.target].is_generator
            if is_generator:
                self._block(use.code, use.target, use.site, use=use, detail=findings.ITERATED)
            elif use.runner is not None:
                self.run[use.site] = use.target
            elif use.place == "body" and self._awaits(owner):
                sites = self.loops if use.kind == "loop" else self.awaited if use.form == "await" else self.entered
                sites[use.site] = use.target
            else:
                self._block(use.code, use.target, use.site, use=use)

    def _gives_coroutine(self, use: Use) -> bool:
        """Tell whether what is called or entered is async once the project is converted."""
        if use.kind == "kwik":
            return True
        if use.kind == "project":
            return use.target in self.converted
        if use.kind == "loop":
            # In a function that is ``async def`` already, it fails today.
            return use.holder in self.final.inside and use.holder not in self.facts.asynchronous
        return use.needs <= self.rewritten if use.needs else self._has_async_session(use.code.owner)

    def _passes_async_session(self, code: Site[libcst.Call], callee: str) -> bool:
        """
        Tell whether code outside the event loop gives an async session to a function that is not converted.

        In the event loop the function would run there too, and be converted or reported itself.
        """
        passed = self.facts.uses.passes.get(code.node, frozenset())
        is_inside = self._runs_async(code.owner)
        return not is_inside and callee in self.facts.reaching and not passed.isdisjoint(self.rewritten)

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
    ) -> None:
        """Record a coroutine that is not awaited; without ``use``, the function around it is what counts."""
        within = None if use is None else use.within
        found, reason, key = self._finding(code.owner, code.caller, use)
        self._record(Blocked(site, target, code.caller, found, detail or reason, within=within, fix=fix), key)

    def _finding(  # noqa: PLR0911
        self, owner: FunctionInfo | ClassInfo | None, holder: str, use: Use | None
    ) -> tuple[str | None, str, Key]:
        """Return the code, the reason and the key of the finding for a coroutine in the code of ``holder``."""
        facts = self.facts
        is_function = isinstance(owner, FunctionInfo)
        if is_function and holder in facts.excluded:
            return None, findings.EXCLUDED, ("", holder)
        if is_function and holder in facts.tasks:
            return None, findings.TASK, ("", holder)
        if use is not None and use.place != "body":
            code = "CV034" if use.consumer is not None else "CV030"
            return code, findings.PLACES[use.place], ("", holder)
        if not is_function:
            return "CV022", findings.OUTSIDE, ("holder", holder)
        own = own_stay(facts, holder, facts.pinned)
        stay = own if holder in facts.asynchronous else self.final.stays.get(holder)
        if own is not None and own.kind == "context":
            return "CV030", own.detail, ("", holder)
        if holder in self.split:
            return "CV020", findings.PINNED.format(self.split[holder][1]), self._family_key("CV020", holder)
        if stay is None:
            return "CV022", findings.NOT_CONVERTED, ("holder", holder)
        if stay.kind == "external":
            return "CV031", findings.EXTERNAL, ("external", stay.function)
        if own is None:
            reason = findings.FAMILY.format(stay.function, findings.describe(stay))
            return "CV022", reason, self._family_key("CV022", holder)
        reason = findings.KEPT if holder in facts.kept else findings.PINNED.format(own.detail)
        return "CV022", reason, ("holder", holder)

    def _family_key(self, code: str, function: str) -> Key:
        """Return the key of the finding for a function whose family stays sync: the reason is reported once for all."""
        return (code, self.facts.families.of(function))

    # -- calls the resolver does not prove, threads and values --------------------------------------------------

    def place_edges(self) -> None:
        """Record the calls of converted functions that go through a thread, or that are not proven."""
        facts = self.facts
        proven = {use.code.node for use in facts.uses.uses if use.kind == "project"}
        settled = facts.graph.code.awaited | facts.uses.run_by.keys() | proven
        calls = {site.node: site for site in facts.graph.code.calls}
        for edge in facts.graph.edges:
            if edge.node not in calls or edge.node in facts.more:
                continue
            code = calls[edge.node]
            site = CallSite(edge.module, *astuple(edge.span))
            if edge.callee not in self.converted:
                if edge.kind in {"call", "unproven"} and self._passes_async_session(code, edge.callee):
                    self._block(code, edge.callee, site, detail=findings.PASSES_ASYNC)
                continue
            if edge.kind == "thread":
                is_kept = code.caller in facts.kept or code.caller in facts.tasks or code.caller in facts.excluded
                if not is_kept and direct_offload(edge.node, code.scope, facts.symbols) == edge.callee:
                    self.offloaded[site] = edge.callee
                else:
                    self._block(code, edge.callee, site, detail=findings.IN_THREAD)
            elif edge.kind == "run_sync":
                self._record(Blocked(site, edge.callee, edge.caller, "CV030", RUN_SYNC), ("", edge.caller))
            elif edge.kind == "unproven" and edge.node not in settled:
                if isinstance(edge.node.func, libcst.Call) and self._makes_manager(edge.node.func, code.scope):
                    continue  # the function is reported where ``contextmanager`` gets it
                self._block(code, edge.callee, site, detail=self._why_hidden(edge.callee), fix=findings.AWAIT_HIDDEN)
        self._place_wrappers()

    def _why_hidden(self, function: str) -> str:
        """Return why a call that leads to a function does not prove that it gives its coroutine."""
        symbols = self.facts.symbols
        info = symbols.functions[function]
        if info.class_name is not None and symbols.is_protocol(info.class_name):
            return findings.OF_PROTOCOL.format(info.class_name)
        unknown = [f"`{name}`" for name in info.decorators if not is_transparent(name, symbols)]
        return findings.HIDDEN.format(", ".join(unknown)) if unknown else findings.UNPROVEN

    def place_untyped(self) -> None:
        """Record what functions await on an async object that only the calls of async code show them to have."""
        facts = self.facts
        reader = UntypedReader(facts.symbols, facts.graph, facts.uses, self.final.failed)
        infos = (info for info in facts.symbols.function_of.values() if self._runs_async(info))
        for use in reader.read(info.scope for info in infos):
            self._block(use.code, use.target, use.site, detail=findings.UNTYPED, fix=findings.ANNOTATE)

    def _place_wrappers(self) -> None:
        """Record the calls that a decorator of the project makes of a converted function it is written on."""
        facts = self.facts
        code_of: dict[str, list[Site[libcst.Call]]] = {}
        wrappers = {name for others in facts.graph.wrappers.values() for name in others}
        for site in facts.graph.code.calls:
            if site.caller in wrappers:
                code_of.setdefault(site.caller, []).append(site)
        for function, others in facts.graph.wrappers.items():
            if function not in self.converted or any(name in facts.asynchronous for name in others):
                continue  # the decorator has a wrapper for coroutines
            if facts.uses.decorators.give_coroutine(facts.symbols.functions[function]) and not (
                self.converted & set(others)
            ):
                continue
            for name in others:
                decorator = facts.symbols.functions.get(name.rpartition(".<locals>.")[0])
                given = set() if decorator is None else {parameter.name for parameter in decorator.parameters}
                for site in code_of.get(name, ()):
                    func = site.node.func
                    is_given = isinstance(func, libcst.Name) and func.value in given - site.scope.bindings.keys()
                    if is_given and site.node not in facts.graph.code.awaited:
                        self._block(site, function, _at(facts, site), detail=findings.DECORATED)

    def place_references(self) -> None:
        """Record the converted functions that are passed on or kept in a table, where nothing says who calls them."""
        facts, symbols = self.facts, self.facts.symbols
        in_threads = {(edge.node, edge.callee) for edge in facts.graph.edges if edge.kind in {"thread", "run_sync"}}
        called = {
            facts.families.of(use.target)[0]
            for use in facts.uses.uses
            if use.kind == "project" and self._awaits(use.code.owner) and use.holder != use.target
        }
        unproven = {
            facts.families.of(edge.callee)[0]
            for edge in facts.graph.edges
            if edge.kind == "unproven" and edge.caller != edge.callee
        }
        called |= unproven
        given = set(facts.more.values())
        seen: set[str] = set()
        for reference in facts.graph.references:
            function = reference.function
            if function not in self.converted or (reference.receiver, function) in in_threads:
                continue
            if function in given and reference.use == "value":
                continue  # a fixture gives it to the calls that are known
            site = CallSite(reference.module, *astuple(reference.span))
            scope = symbols.scope_named(reference.holder, reference.module)
            if consumer_of(reference, symbols) is not None:
                self._record(Blocked(site, function, reference.holder, "CV030", CALLBACK), ("", reference.holder))
            elif self._is_managed(reference, scope):
                key = ("holder", reference.holder)
                self._record(Blocked(site, function, reference.holder, "CV022", findings.MANAGED), key)
            elif self._is_unrooted(function) and function not in seen:
                seen.add(function)
                is_called = facts.families.of(function)[0] in called
                code, reason = ("CV011", findings.PASSED_ON) if is_called else ("CV022", findings.IN_TABLE)
                self._record(Blocked(site, function, reference.holder, code, reason), ("value", function))
        for name in sorted(self.converted - seen):
            info = symbols.functions[name]
            is_open = facts.families.of(name)[0] in called or facts.uses.decorators.give_coroutine(info)
            # A fixture outside the tests is a registration that was not followed.
            if self._is_unrooted(name) and not is_open and info.pytest_role is None:
                unknown = [found for found in info.decorators if not is_transparent(found, symbols)]
                # What a decorator of the project does with it is known.
                if len(unknown) > (name in facts.graph.wrappers):
                    site = CallSite(info.module, *astuple(info.span))
                    self._record(Blocked(site, name, name, "CV022", findings.UNDER_DECORATOR), ("value", name))

    def _is_unrooted(self, function: str) -> bool:
        return function not in self.facts.roots.async_roots and function not in self.facts.forced

    def _is_managed(self, reference: ValueReference, scope: Scope) -> bool:
        """Tell whether ``contextmanager(...)`` is called with a generator, which it needs to be a sync one."""
        is_manager = reference.call is not None and self._makes_manager(reference.call, scope)
        return is_manager and self.facts.symbols.functions[reference.function].is_generator

    def _makes_manager(self, call: libcst.Call, scope: Scope) -> bool:
        return self.facts.symbols.resolve(call.func, scope) == names.CONTEXT_MANAGER

    def uncalled(self) -> tuple[str, ...]:
        """Return the converted functions that nothing in sight leads to."""
        graph = self.facts.graph
        known = {edge.callee for edge in graph.edges if edge.caller != edge.callee}
        known |= {reference.function for reference in graph.references} | set(self.facts.more.values())
        known |= {blocked.target for blocked, _ in self.blocked.values()}
        unrooted = filter(self._is_unrooted, sorted(self.converted))
        return tuple(name for name in unrooted if known.isdisjoint(self.facts.families.of(name)))

    # -- findings ----------------------------------------------------------------------------------------------

    def findings(self) -> tuple[tuple[Blocked, ...], tuple[Entry, ...]]:
        """Return what is not awaited, each with the entry that covers it, and all entries."""
        report = findings.Findings(self.facts)
        by_key: dict[Key, list[Blocked]] = {}
        for blocked, key in self.blocked.values():
            if blocked.code in findings.MADE_HERE:
                by_key.setdefault(key, []).append(blocked)
        for name in self.split:
            by_key.setdefault(self._family_key("CV020", name), [])
        for name in self._reaching_from_outside() - self.split.keys():
            by_key.setdefault(("external", name), [])
        made = {key: report.entry_for(key, sorted(items, key=_place), self.split) for key, items in by_key.items()}
        blocked = [replace(item, entry=made.get(key)) for item, key in self.blocked.values()]
        others = (*report.unfollowed(), *report.missing_parameters())
        return tuple(sorted(blocked, key=_place)), tuple(sorted({*made.values(), *others}))

    def _reaching_from_outside(self) -> set[str]:
        """Return the methods a library calls that lead to a coroutine through functions they keep sync."""
        facts = self.facts
        external = {name for name in facts.kept if (stay := own_stay(facts, name, {})) and stay.kind == "external"}
        return {edge.caller for edge in facts.graph.edges if edge.caller in external and edge.callee in self.wanted}


def _at(facts: Facts, site: Site[libcst.Call]) -> CallSite:
    return CallSite(site.module, *astuple(facts.symbols.span_of(site.module, site.node)))


def _place(blocked: Blocked) -> tuple[CallSite, str]:
    return blocked.site, blocked.target
