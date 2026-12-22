"""
The blocking calls that run in the event loop (``CV070``), and the handlers of events that make some (``CV071``).

``blocking`` says which calls block. This module follows the code that runs in the event loop to them:

- from every function that is ``async def`` once the project is converted;
- from the methods in the place of those of a library, which stay sync: nothing in sight calls them, and they count as
  run by async code. Not so for those that only the project calls (constructors, context managers of ``contextlib``),
  for those of a client that blocks, which run where it is used, for those that a library runs in a thread, a process or
  a command, and for the methods of a ``TestCase``;
- from the handlers of events of SQLAlchemy, which run in the event loop with the statement or commit that causes them.

It follows the calls of the graph, the functions given to what calls them at once (``sorted(xs, key=f)``), overrides
and the wrappers of decorators, but nothing that runs in a thread, also when that is a lambda. So a route or dependency
that stays ``def`` counts only when async code calls it, and so does a function of ``keep_sync``. This is more exact
than ``Analysis.in_async_code``, which does not look at the lambda a call is in, and does not enter the functions that
``keep_sync`` keeps or that ``run_sync`` runs. Tests lead to code of the tests alone, and the application to its own:
what only a test runs in the event loop does not block it for anyone else.

There is one ``CV070`` for each call that blocks. It has the shortest chain to the call, the first by name of several,
and the other functions from which the event loop gets there; an ``async def`` goes before a method that a library
calls. A client that is made and used in one expression is one call. A handler has one ``CV071`` for all it does: its
calls have no ``CV070``, and the entry says when other async code gets to them.

**What is not seen**, and so not reported:

- blocking code outside the setting ``blocking_modules``. Its default has neither ``pathlib.Path.read_text``,
  ``shutil`` and ``os`` nor ``httpx.get``, other database drivers, or work that keeps the processor busy;
- the reads of an open file or of a response: the call that gave it is reported;
- a function that is passed to another one, kept in a table or started by a scheduler, unless what calls it is known;
- a client in a list or dictionary, one that a method of another client gives, and what a library does with one;
- the functions that a library calls because of a decorator, such as the validators of Pydantic; handlers of events are
  the exception;
- what runs once, at the import of a module or in a plain ``def`` handler of the startup;
- the tasks of Celery, whose worker has nothing else to run, unless async code calls one as a function;
- functions with a parameter typed as a sync connection, which are those of migrations, unless they handle an event.

**What may be harmless**: a call at the startup, in an ``async def`` lifespan; one in an ``async def`` test; one on a
socket that is set not to block; and one in a method of a class with the base of a library that nothing calls in the
event loop.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.blocking import BlockingCalls, canonical, external_bases, is_below
from kwik_migrate.convert.calls import CONSTRUCTORS
from kwik_migrate.convert.codes import entry
from kwik_migrate.convert.config import DEFAULT_BLOCKING_MODULES
from kwik_migrate.convert.contexts import EVENT_HANDLER
from kwik_migrate.convert.findings import MANY, listed
from kwik_migrate.convert.inference import PROPERTIES
from kwik_migrate.convert.roots import EXTERNAL_OVERRIDE, UNITTEST
from kwik_migrate.convert.scopes import Assigned
from kwik_migrate.convert.symbols import FunctionInfo

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence

    from kwik_migrate.convert.analysis import Analysis
    from kwik_migrate.convert.calls import CallEdge
    from kwik_migrate.convert.config import Config
    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.report import Entry

NOT_IN_THE_LOOP = (
    *("threading", "multiprocessing", "concurrent", "socketserver", "http.server"),  # threads and processes
    *("celery", "argparse", "click", "typer"),  # workers and commands
    "contextlib",  # only the project calls these
    *DEFAULT_BLOCKING_MODULES,  # a client calls them in the thread that uses it, and that call is reported
)
"""The modules, or classes, that do not call a method in the event loop unless the project does so."""

WITH_RUN_BLOCKING = f"with `{names.RUN_BLOCKING}`"
MOVE = "move the code that needs it to a function of its own, and `await run_blocking(...)` that"
IN_LAMBDA = "a lambda cannot await: `await run_blocking(...)` what calls it"
IN_GENERATOR = "a generator expression cannot await: `await run_blocking(...)` what reads it"
IN_WRAPPER = "give the decorator an `async def` wrapper for coroutine functions, which can `await run_blocking(...)`"
OUTSIDE_RUN_SYNC = "`run_sync` runs its function in the event loop: `await run_blocking(...)` before or after it"
IN_HANDLER = (
    f"take it out of the handler: `{names.AFTER_COMMIT}(session, fn, ...)` runs `fn` in a thread after the commit, and "
    f"the async code around the statement can `await run_blocking(fn, ...)`, {WITH_RUN_BLOCKING}"
)

INLINE = (libcst.Lambda, libcst.GeneratorExp, libcst.Call)

MAX_CALLEE = 60
"""How long the code of a callee may be to be repeated in a fix."""

Chain = tuple[str, ...]
"""Functions that call each other, from the one that runs in the event loop."""


@dataclass(frozen=True, eq=False)
class _Handler:
    """A handler of events: a function, or a ``node``, the lambda in the body of ``module``, class or function."""

    label: str
    module: str
    line: int
    starts: tuple[str, ...]
    """The functions that run first: the handler itself, or what the lambda calls."""
    node: libcst.Lambda | None = None


def report(analysis: Analysis, config: Config) -> list[Entry]:
    """Return the entries for the blocking calls that run in the event loop, in the order of the source."""
    return _Report(analysis, config).entries()


def _chains(starts: Iterable[str], called: Mapping[str, Sequence[str]], without: Collection[str]) -> dict[str, Chain]:
    """Return the functions that ``starts`` lead to, each with its shortest chain, the first by name of several."""
    found: dict[str, Chain] = {name: (name,) for name in starts if name not in without}
    level = dict(found)
    while level:
        following: dict[str, Chain] = {}
        for chain in level.values():
            for callee in called.get(chain[-1], ()):
                if callee not in found and callee not in without:
                    longer = (*chain, callee)
                    following[callee] = min(longer, following.get(callee, longer))
        found |= following
        level = following
    return found


def _through(chain: Chain) -> str:
    return " -> ".join(f"`{name}`" for name in chain)


def _listed(functions: Sequence[str]) -> str:
    named = [f"`{name}`" for name in functions[:MANY]]
    rest = len(functions) - len(named)
    return listed([*named, *([f"{rest} more"] if rest else [])])


def _shown(target: str) -> str:
    return f"`{target.removeprefix('builtins.')}`"


class _Report:
    """Finds the blocking calls of a project, and how the event loop gets to each."""

    def __init__(self, analysis: Analysis, config: Config) -> None:
        self._facts = analysis.facts
        self._symbols = analysis.facts.symbols
        self._graph = analysis.facts.graph
        self._blocking = BlockingCalls(self._symbols, self._graph, config)
        self._coroutines = analysis.to_async | {
            info.name for info in self._symbols.function_of.values() if info.is_async
        }
        """The functions that are ``async def`` after the conversion, in one of their definitions at least."""
        self._to_async = analysis.to_async
        self._in_threads = set(self._given_to_threads())
        """The lambdas and generator expressions that another thread runs, and the calls whose result it reads."""
        self._lambdas = {node: site for site in self._graph.code.calls for node in self._listening(site)}
        """The lambdas that are handlers of events, each with the call of ``listen``."""
        self._entered = {site.node for site in self._graph.code.entered}
        self._tests = frozenset(name for name in self._symbols.functions if self._facts.is_test_code(name))
        self._hooks = self._find_hooks()
        self._called = self._find_called()
        self._callers: dict[str, list[str]] = {}
        for caller, callees in self._called.items():
            for callee in callees:
                if (caller in self._tests) == (callee in self._tests):
                    self._callers.setdefault(callee, []).append(caller)
        self._sites: dict[str, list[Site[libcst.Call]]] = {}
        for site in self._graph.code.calls:
            if self._in_threads.isdisjoint(site.within):
                self._sites.setdefault(site.caller, []).append(site)
        self._known: dict[str, dict[Site[libcst.Call], str]] = {}

    # -- what runs where ---------------------------------------------------------------------------------------

    def _given_to_threads(self) -> Iterator[libcst.BaseExpression]:
        symbols = self._symbols
        for site in self._graph.code.calls:
            func = site.node.func
            method = func.attr.value if isinstance(func, libcst.Attribute) else ""
            name = symbols.resolve(func, site.scope) or ""
            is_reader = any(symbols.is_subclass(name, reader) for reader in names.READ_IN_THREAD)
            if is_reader or name in names.THREADS or method in names.THREAD_METHODS:
                for arg in site.node.args:
                    yield from self._inline(arg.value, site.scope)

    def _inline(self, node: libcst.BaseExpression, scope: Scope) -> Iterator[libcst.BaseExpression]:
        """Yield the lambda, generator expression or call an argument is, also in a variable or in ``partial``."""
        match node:
            case libcst.Name(value=name):
                for binding in self._symbols.possible_bindings(name, scope)[1]:
                    if isinstance(binding, Assigned) and isinstance(binding.value, INLINE):
                        yield binding.value
            case libcst.Call(func=func, args=args) if self._symbols.resolve(func, scope) == names.PARTIAL:
                for arg in args:
                    yield from self._inline(arg.value, scope)
            case _ if isinstance(node, INLINE):
                yield node

    def _listening(self, site: Site[libcst.Call]) -> Iterator[libcst.Lambda]:
        if self._symbols.resolve(site.node.func, site.scope) == names.EVENT_LISTEN:
            for arg in site.node.args:
                yield from (node for node in self._inline(arg.value, site.scope) if isinstance(node, libcst.Lambda))

    def _find_called(self) -> dict[str, tuple[str, ...]]:
        """
        Return what each function runs in its own thread.

        A decorator that has a variant of its wrapper for coroutine functions does not run the other one around them.
        """
        found = self._facts.calls_that(self._is_followed, with_threads=False)
        for name in found.keys() & self._coroutines & self._symbols.functions.keys():
            idle = self._facts.uses.decorators.of(self._symbols.functions[name]).idle
            found[name] = tuple(callee for callee in found[name] if callee not in idle)
        return found

    def _is_followed(self, edge: CallEdge) -> bool:
        """Tell whether a call runs the function where it is: not in a lambda for later, or as a generator elsewhere."""
        is_read_elsewhere = edge.node in self._in_threads and self._symbols.functions[edge.callee].is_generator
        is_later = not (self._in_threads | self._lambdas.keys()).isdisjoint(edge.within)
        return not is_read_elsewhere and not is_later

    def _find_hooks(self) -> frozenset[str]:
        """Return the methods that a library calls, as far as it may do so in the event loop."""
        return frozenset(
            name
            for name, reason in self._facts.kept.items()
            if reason == EXTERNAL_OVERRIDE and self._may_be_in_loop(name)
        )

    def _may_be_in_loop(self, method: str) -> bool:
        cls = self._symbols.functions[method].class_name or ""
        bases = external_bases(cls, self._symbols)
        is_apart = bases and all(any(is_below(canonical(base), module) for module in NOT_IN_THE_LOOP) for base in bases)
        is_test = any(
            base.endswith(UNITTEST)
            for name in (cls, *self._symbols.subclasses(cls))
            for base in external_bases(name, self._symbols)
        )
        return not is_apart and not is_test and method.rpartition(".")[2] not in CONSTRUCTORS

    def _handlers(self) -> Iterator[_Handler]:
        """Yield the handlers of events, without those that the configuration keeps sync."""
        for name, reason in self._facts.sync_only.items():
            if reason == EVENT_HANDLER and name not in self._facts.kept:
                info = self._symbols.functions[name]
                yield _Handler(f"`{name}`", info.module, info.span.line, (name,))
        for node, site in self._lambdas.items():
            starts = tuple(
                edge.callee
                for edge in self._graph.edges
                if node in edge.within and edge.kind != "thread" and self._in_threads.isdisjoint(edge.within)
            )
            line = self._symbols.span_of(site.module, node).line
            yield _Handler(f"the lambda given to `listen` in `{site.caller}`", site.module, line, starts, node)

    # -- the calls ---------------------------------------------------------------------------------------------

    def _calls_of(self, function: str) -> dict[Site[libcst.Call], str]:
        """Return the calls that block in the code of a function, or of a module or class, with what they call."""
        if function not in self._known:
            sites = self._sites.get(function, ())
            found = {site: target for site in sites if (target := self._blocking.target(site)) is not None}
            inner = {node for site in found for node in _inside_callee(site.node)}
            self._known[function] = {site: target for site, target in found.items() if site.node not in inner}
        return self._known[function]

    def _reached(self, starts: Iterable[str], without: Collection[str]) -> dict[str, Chain]:
        """Return the functions that ``starts`` lead to, each with its chain; tests and application are kept apart."""
        starts, own = set(starts), self._symbols.functions.keys() - self._tests
        outside = _chains(starts - self._tests, self._called, self._tests | without)
        return outside | _chains(starts & self._tests, self._called, own | without)

    def _others(self, chain: Chain) -> list[str]:
        """Return the other functions from which the event loop gets to the last one of a chain: each needs an edit."""
        found: set[str] = set()
        pending, seen = [chain[-1]], {chain[-1]}
        while pending:
            name = pending.pop()
            if name in self._coroutines or name in self._hooks:
                found.add(name)
            if name not in self._coroutines:
                following = set(self._callers.get(name, ())) - seen
                seen |= following
                pending += following
        return sorted(found - set(chain))

    def entries(self) -> list[Entry]:
        """Return the entries, in the order of the source."""
        without = self._facts.excluded | self._blocking.functions
        running = self._reached(self._coroutines - self._facts.in_task.keys(), without)
        hooks = self._reached(self._hooks, without | running.keys())
        found: list[tuple[str, int, int, Entry]] = []
        covered: set[Site[libcst.Call]] = set()
        for handler in self._handlers():
            calls = self._calls_in(handler)
            if calls:
                path = self._symbols.index.modules[handler.module].path
                made = entry("CV071", path, handler.line, self._told(handler, calls), IN_HANDLER)
                found.append((str(path), handler.line, 0, made))
                covered |= calls.keys()
        for name, chain in (running | hooks).items():
            for site, target in self._calls_of(name).items():
                if site in covered or self._is_other(site, chain):
                    continue
                path = self._symbols.index.modules[site.module].path
                span = self._symbols.span_of(site.module, site.anchor)
                is_hook = name not in running
                message = f"{_shown(target)} blocks the event loop: {_through(chain)}"
                if called := [f"`{function}`" for function in chain if function in self._hooks]:
                    message += f"; a library calls {listed(called)}"
                if others := self._others(chain):
                    message += f"; also from {_listed(others)}"
                fix = self._fix_in_hook(site, chain) if is_hook else self._fix(site, chain)
                found.append((str(path), span.line, span.column, entry("CV070", path, span.line, message, fix)))
        return [made for *_, made in sorted(found)]

    def _is_other(self, site: Site[libcst.Call], chain: Chain) -> bool:
        """Tell whether a call is in the sync one of several definitions of a function, and another is async."""
        is_sync = isinstance(site.owner, FunctionInfo) and not site.owner.is_async
        return is_sync and len(chain) == 1 and chain[0] in self._coroutines and chain[0] not in self._to_async

    def _calls_in(self, handler: _Handler) -> dict[Site[libcst.Call], tuple[str, Chain]]:
        """Return what blocks in a handler, with the target and the functions between the two."""
        found: dict[Site[libcst.Call], tuple[str, Chain]] = {}
        if handler.node is not None:
            caller = self._lambdas[handler.node].caller
            calls = self._calls_of(caller).items()
            found |= {site: (target, ()) for site, target in calls if handler.node in site.within}
        for name, chain in self._reached(handler.starts, self._coroutines | self._blocking.functions).items():
            between = chain if handler.node is not None else chain[1:]
            for site, target in self._calls_of(name).items():
                if self._lambdas.keys().isdisjoint(site.within):
                    found[site] = target, between
        return found

    def _told(self, handler: _Handler, calls: Mapping[Site[libcst.Call], tuple[str, Chain]]) -> str:
        """Return the message for a handler: what it calls and where, and what else gets to these calls."""
        parts = []
        for site, (target, between) in sorted(calls.items(), key=lambda item: (item[0].module, self._line(item[0]))):
            where = f"line {self._line(site)}" + (f" of `{site.module}`" if site.module != handler.module else "")
            parts.append(f"{_shown(target)} ({where}{f', through {_through(between)}' if between else ''})")
        message = f"{handler.label} is a handler of SQLAlchemy events, which runs in the event loop, and calls "
        message += ", ".join(parts)
        others = sorted({name for site in calls for name in self._others((site.caller,))})
        return f"{message}; also from {_listed(others)}" if others else message

    def _line(self, site: Site[libcst.Call]) -> int:
        return self._symbols.span_of(site.module, site.anchor).line

    # -- what to do --------------------------------------------------------------------------------------------

    def _source(self, module: str, call: libcst.Call) -> str | None:
        """Return the arguments of ``run_blocking`` for a call, None when its callee is too long to be repeated."""
        code = self._symbols.index.modules[module].wrapper.module.code_for_node(call.func)
        if "\n" in code or len(code) > MAX_CALLEE:
            return None
        return f"{code}, ..." if call.args else code

    def _given(self, site: Site[libcst.Call]) -> str | None:
        """
        Return the arguments of ``run_blocking`` for a call that blocks.

        None when a thread has to run more than the call: what is done with a file or a connection in a ``with`` block,
        or what makes the object whose method is called.
        """
        makes_it = any(self._blocking.target(inner) for inner in self._made_in(site))
        return None if site.node in self._entered or makes_it else self._source(site.module, site.node)

    def _made_in(self, site: Site[libcst.Call]) -> list[Site[libcst.Call]]:
        inner = set(_inside_callee(site.node))
        return [other for other in self._sites.get(site.caller, ()) if other.node in inner]

    def _started(self, first: str, callee: str) -> tuple[str | None, CallEdge | None]:
        """
        Return the arguments of ``run_blocking`` for a function that another one runs, with the place where it does.

        They are None when a thread has to run more than the function, as for a context manager.
        """
        edges = [edge for edge in self._graph.edges_from(first) if edge.callee == callee and self._is_followed(edge)]
        edge = min(edges, key=lambda edge: (self._is_in_run_sync(edge), bool(edge.within)), default=None)
        if edge is None:  # it is given to what calls it at once
            given = (ref for ref in self._graph.references if (ref.holder, ref.function) == (first, callee))
            receiver = next(((ref.module, ref.receiver) for ref in given if ref.receiver is not None), None)
            return None if receiver is None else self._source(*receiver), None
        info = self._symbols.functions[callee]
        if not PROPERTIES.isdisjoint(info.decorators):
            return f'getattr, ..., "{info.node.name.value}"', edge
        is_called = edge.kind != "implicit" or info.node.name.value in CONSTRUCTORS
        if not is_called or not isinstance(edge.node, libcst.Call) or names.CONTEXT_MANAGER in info.decorators:
            return None, edge
        source = self._source(edge.module, edge.node)
        is_generator = info.is_generator and source is not None
        return f"list, {source.partition(', ')[0]}(...)" if is_generator else source, edge  # type: ignore[union-attr]

    def _is_in_run_sync(self, edge: CallEdge) -> bool:
        return edge.kind == "run_sync" or edge.node in self._facts.uses.in_run_sync

    def _fix(self, site: Site[libcst.Call], chain: Chain) -> str:
        """Return what to do about a call that an ``async def`` leads to."""
        first, *others = chain
        within, in_run_sync = site.within, site.node in self._facts.uses.in_run_sync
        given = self._given(site)
        if others:
            given, edge = self._started(first, others[0])
            within, in_run_sync = (edge.within, self._is_in_run_sync(edge)) if edge is not None else ((), False)
            if edge is None and others[0] in self._graph.wrappers.get(first, ()):
                return f"{IN_WRAPPER}, {WITH_RUN_BLOCKING}"
        if in_run_sync:
            fix = OUTSIDE_RUN_SYNC
        elif any(isinstance(node, libcst.Lambda) for node in within):
            fix = IN_LAMBDA
        elif any(isinstance(node, libcst.GeneratorExp) for node in within):
            fix = IN_GENERATOR
        else:
            fix = MOVE if given is None else f"`await run_blocking({given})`"
        where = f" in `{first}`" if others else ""
        return f"{fix}{where}, {WITH_RUN_BLOCKING}"

    def _fix_in_hook(self, site: Site[libcst.Call], chain: Chain) -> str:
        """Return what to do about a call in a method that a library calls, which cannot await."""
        given = self._given(site) if len(chain) == 1 else self._started(chain[0], chain[1])[0]
        what = "fn, ..." if given is None else given
        fix = f"`{names.BRIDGE_WAIT}(run_blocking({what}))` in `{chain[0]}`, {WITH_RUN_BLOCKING}"
        return fix if given is not None else f"{fix}, where `fn` has all the code that needs it"


def _inside_callee(call: libcst.Call) -> Iterator[libcst.CSTNode]:
    """Yield the calls that make the object whose method is called."""
    node: libcst.CSTNode = call.func
    while isinstance(node, libcst.Attribute | libcst.Subscript | libcst.Call):
        if isinstance(node, libcst.Call):
            yield node
        node = node.func if isinstance(node, libcst.Call) else node.value
