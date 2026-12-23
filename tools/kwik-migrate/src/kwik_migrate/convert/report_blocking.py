"""
The blocking calls that run in the event loop (``CV070``), and the handlers of events that make some (``CV071``).

``blocking`` says which calls block, ``blocking_reach`` what the event loop runs, and ``blocking_fixes`` what to do.
The event loop runs, with all they call in the same thread:

- the functions that are ``async def`` once the project is converted. Not those of ``keep_sync``, which count as any
  other function does, when async code calls them; and not those that only tasks of Celery and scripts are seen to lead
  to, because these have an event loop for themselves;
- the methods in the place of those of a library, which stay sync: nothing in sight calls them, and they count as run by
  async code. Not so for those that only the project calls (constructors, context managers of ``contextlib``), for
  those of a client that blocks, which run where it is used, for those that a library runs in a thread, a process or a
  command, and for the methods of a ``TestCase``;
- the handlers of events of SQLAlchemy, which run with the statement or commit that causes them, but for those that only
  a task or a script adds.

A route or dependency that stays ``def`` has a thread, and counts when async code calls it. Code of the tests has no
entries, and what only tests call in the application has none either: what blocks the event loop of a test is harmless.

There is one ``CV070`` for each call that blocks. It has the shortest chain to the call, the first by name of several,
and the other functions from which the event loop gets there; an ``async def`` goes before a method that a library
calls. A client that is made and used in one expression is one call. A handler has one ``CV071`` for all it does: its
calls have no ``CV070``, and the entry says when other async code gets to them.

**What is not seen**, and so not reported:

- blocking code outside the setting ``blocking_modules``: its default has the usual clients and the methods of files,
  and neither ``shutil`` and ``os`` nor work that keeps the processor busy, nor ``pool.submit(f).result()``;
- the reads of an open file or of a response: the call that gave it is reported;
- what an edit made by half leaves in the event loop, as in ``for y in await run_blocking(map, f, x)`` or in the reads
  of ``await run_blocking(open, x)``;
- a function or lambda that is given to another function of the project, or to one of a library that is not known to
  call it at once, ``kwik.bridge.call_sync`` included; one that is a default argument, is kept in a table, or is
  started by a scheduler; the ``default`` of a column in the class of a model; a lambda in a variable of a module;
  ``partial(f)()``, and ``(f if x else g)()`` for functions of a library;
- a generator that something of a library reads before a thread gets the result, as in
  ``await run_blocking(save, x.write_all(rows()))``;
- an object in a list, a dictionary or a ``ContextVar``, one that a method of a client gives, one of an unpacked tuple,
  one of which an attribute was set from outside its class, and what a library does with an object;
- what ``async with`` gives, unless a type says it or it enters a function under ``asynccontextmanager``;
- a method that is kept in a variable or an attribute, or read with ``getattr``, one of the members of an enum, and what
  a parameter typed as a ``Protocol`` stands for, when nothing shows what it gets;
- special methods, other than those of ``with`` and ``__call__``, and the decorators of classes;
- the functions that a library calls because of a decorator or of their name, such as the validators and the
  ``model_post_init`` of Pydantic; handlers of events are the exception;
- a function of the project that the setting names, when ``run_sync`` runs it;
- what runs once, at the import of a module or in a plain ``def`` handler of the startup;
- functions with a parameter typed as a sync connection, which are those of migrations, unless they handle an event;
- that a class keeps its ``sqlite3`` connection (``self.c = connect(...)`` in ``__init__`` or ``open``), or that a plain
  generator yields a cursor to a loop that uses it: the call is reported, but its advice gives a thread only that
  function, and the connection then fails in any other.

**What may be harmless**: a call at the startup, in an ``async def`` lifespan; one on a socket that is set not to block;
and one in a method of a class with the base of a library that nothing calls in the event loop.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from kwik_migrate.convert.blocking import BlockingCalls, canonical, external_bases, is_below
from kwik_migrate.convert.blocking_fixes import IN_HANDLER, Fixes
from kwik_migrate.convert.blocking_reach import LISTEN, Reach
from kwik_migrate.convert.calls import CONSTRUCTORS
from kwik_migrate.convert.codes import entry
from kwik_migrate.convert.config import DEFAULT_BLOCKING_MODULES
from kwik_migrate.convert.contexts import EVENT_HANDLER
from kwik_migrate.convert.findings import MANY, listed
from kwik_migrate.convert.inference import UNKNOWN
from kwik_migrate.convert.roots import EXTERNAL_OVERRIDE, UNITTEST
from kwik_migrate.convert.session_calls import is_inside

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    import libcst

    from kwik_migrate.convert.analysis import Analysis
    from kwik_migrate.convert.blocking_reach import Blocker, Chain
    from kwik_migrate.convert.config import Config
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.report import Entry

NOT_IN_THE_LOOP = (
    *("threading", "multiprocessing", "concurrent", "socketserver", "http.server"),  # threads and processes
    *("celery", "argparse", "click", "typer"),  # workers and commands
    *("contextlib", "pathlib"),  # only the project calls these
    *("httpx.BaseTransport", "httpx.HTTPTransport", "httpx.WSGITransport"),  # a client calls these where it is used
    *DEFAULT_BLOCKING_MODULES,
)
"""The modules, or classes, that do not call a method in the event loop unless the project does so."""


@dataclass(frozen=True, eq=False)
class _Handler:
    """
    A handler of events: ``start`` is its function, or the name of its lambda in ``Reach.lambdas``.

    ``given`` has the call of ``listen`` for a function of a library, with its name.
    """

    label: str
    module: str
    line: int
    start: str = ""
    given: tuple[Site[libcst.Call], str] | None = None


def report(analysis: Analysis, config: Config) -> list[Entry]:
    """Return the entries for the blocking calls that run in the event loop, in the order of the source."""
    return _Report(analysis, config).entries()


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
        self._code = analysis.facts.graph.code
        self._reach = analysis.reach
        if config != analysis.facts.config:
            self._reach = Reach(analysis, BlockingCalls(self._symbols, analysis.facts.graph, config))
        self._blocking = self._reach.blocking
        self._replaced = analysis.listeners.replaced
        self._fixes = Fixes(analysis, self._reach, self._blocking)
        self._hooks = frozenset(
            name
            for name, reason in self._facts.kept.items()
            if reason == EXTERNAL_OVERRIDE and self._may_be_in_loop(name)
        )
        """The methods that a library calls, as far as it may do so in the event loop."""

    # -- where the event loop enters ---------------------------------------------------------------------------

    def _may_be_in_loop(self, method: str) -> bool:
        cls = self._symbols.functions[method].class_name or ""
        bases = external_bases(cls, self._symbols)
        is_apart = bases and all(
            any(is_below(canonical(base), canonical(module)) for module in NOT_IN_THE_LOOP) for base in bases
        )
        is_test = any(
            base.endswith(UNITTEST)
            for name in (cls, *self._symbols.subclasses(cls))
            for base in external_bases(name, self._symbols)
        )
        return not is_apart and not is_test and method.rpartition(".")[2] not in CONSTRUCTORS

    def _handlers(self) -> Iterator[_Handler]:
        """
        Yield the handlers of events, without those that the configuration keeps sync, or that a task or script adds.

        One that ``after_commit`` of kwik takes the place of has the entry that says so.
        """
        for name, reason in self._facts.sync_only.items():
            is_left = name in self._facts.kept or name in self._replaced.functions or is_inside(name, self._reach.apart)
            if reason == EVENT_HANDLER and not is_left:
                info = self._symbols.functions[name]
                yield _Handler(f"`{name}`", info.module, info.span.line, name)
        for name, site in self._reach.lambdas.items():
            if site.node in self._replaced.calls or is_inside(site.caller, self._reach.apart):
                continue
            line = int(name.rpartition("<lambda:")[2].partition(":")[0])
            yield _Handler(f"the lambda given to `listen` in `{site.caller}`", site.module, line, name)
        for site in self._code.calls:
            is_left = site.node in self._replaced.calls or is_inside(site.caller, self._reach.apart)
            is_listener = self._reach.how_given(site.node, site.scope) == LISTEN
            if is_listener and not is_left and (found := self._reach.given(site)):
                label = f"{_shown(found)}, given to `listen` in `{site.caller}`,"
                yield _Handler(label, site.module, self._place(site)[0], given=(site, found))

    # -- the entries -------------------------------------------------------------------------------------------

    def entries(self) -> list[Entry]:
        """Return the entries, in the order of the source."""
        without = self._facts.excluded | self._blocking.functions
        running = self._reach.running
        hooks = self._reach.chains(self._hooks, without | self._reach.coroutines | running.keys())
        found: list[tuple[str, int, int, Entry]] = []
        covered: set[Blocker] = set()
        for handler in self._handlers():
            if handler.module in self._facts.test_modules:
                continue
            calls = [] if handler.given is not None else self._calls_in(handler.start)
            if calls or handler.given is not None:
                path = self._symbols.index.modules[handler.module].path
                made = entry("CV071", path, handler.line, self._told(handler, calls), IN_HANDLER)
                found.append((str(path), handler.line, 0, made))
                covered.update(blocker for blocker, _ in calls)
        for name, chain in (running | hooks).items():
            for blocker in self._reach.blockers(name):
                if blocker not in covered:
                    path = self._symbols.index.modules[blocker.site.module].path
                    fix = self._fixes.for_async if name in running else self._fixes.for_hook
                    line, column = self._place(blocker.site)
                    made = entry("CV070", path, line, self._message(blocker, chain), fix(chain, blocker))
                    found.append((str(path), line, column, made))
        return [made for *_, made in sorted(found)]

    def _place(self, site: Site[libcst.BaseExpression]) -> tuple[int, int]:
        span = self._symbols.span_of(site.module, site.anchor)
        return span.line, span.column

    def _message(self, blocker: Blocker, chain: Chain) -> str:
        message = f"{_shown(blocker.target)} blocks the event loop: {_through(chain)}"
        for verb, is_guess in (("calls", False), ("may call", True)):
            called = [f"`{name}`" for name in chain if name in self._hooks and self._is_guess(name) == is_guess]
            if called:
                message += f"; a library {verb} {listed(called)}"
        others = self._others(chain)
        return f"{message}; also from {_listed(others)}" if others else message

    def _is_guess(self, method: str) -> bool:
        """Tell whether nothing says that a library knows a method: it is private, or the base is not known."""
        name = method.rpartition(".")[2]
        is_private = name.startswith("_") and not name.endswith("__")
        bases = external_bases(self._symbols.functions[method].class_name or "", self._symbols)
        return is_private or not bases or UNKNOWN in bases

    def _others(self, chain: Chain) -> list[str]:
        """Return the other functions from which the event loop gets to the last one of a chain: each needs an edit."""
        found: set[str] = set()
        pending, seen = [chain[-1]], {chain[-1]}
        while pending:
            name = pending.pop()
            if name in self._reach.starts or name in self._hooks:
                found.add(name)
            if name not in self._reach.starts:
                following = set(self._reach.callers.get(name, ())) - seen
                seen |= following
                pending += following
        return sorted(name for name in found - set(chain) if chain[-1] in self._reach.chains([name], ()))

    # -- handlers ----------------------------------------------------------------------------------------------

    def _calls_in(self, start: str) -> list[tuple[Blocker, Chain]]:
        """Return what blocks in a handler, with the functions between the two, in the order of the source."""
        without = self._reach.coroutines | self._blocking.functions
        found = [
            (blocker, chain[1:])
            for name, chain in self._reach.chains([start], without).items()
            for blocker in self._reach.blockers(name)
        ]
        return sorted(found, key=lambda item: (item[0].site.module, *self._place(item[0].site)))

    def _told(self, handler: _Handler, calls: Sequence[tuple[Blocker, Chain]]) -> str:
        """Return the message for a handler: what it calls and where, and what else gets to these calls."""
        message = f"{handler.label} is a handler of SQLAlchemy events, which runs in the event loop"
        if handler.given is not None:
            return message
        parts = []
        for blocker, between in calls:
            module = blocker.site.module
            where = f"line {self._place(blocker.site)[0]}" + (f" of `{module}`" if module != handler.module else "")
            parts.append(f"{_shown(blocker.target)} ({where}{f', through {_through(between)}' if between else ''})")
        message += f", and calls {', '.join(parts)}"
        others = sorted({name for _, between in calls for name in self._others((between or (handler.start,))[-1:])})
        return f"{message}; also from {_listed(others)}" if others else message
