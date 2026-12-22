"""
What to do about a call that blocks the event loop.

The blocking work goes to a thread, with ``kwik.concurrency.run_blocking``. The thread has to be given all of it:

- a call that only makes an iterator, opens a file or takes a lock leaves the rest to the event loop, and the next run
  of the tool sees nothing. The thread gets a function with all the work then;
- a function that has the session, or a context of kwik, cannot go: they belong to the event loop;
- several calls of a function, or one in a loop, go together, to one thread, unless the function has to wait between
  them: for an ``await``, one that the conversion adds included, or for something that it does with the session.

The ``await`` stands in the last ``async def`` on the way to the call. What the event loop, a signal, ``run_sync`` or a
library calls has another way, because nothing awaits it. Each text here was tried on running code.
"""

from __future__ import annotations

from dataclasses import astuple
from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.blocking import canonical, external_bases, is_below
from kwik_migrate.convert.blocking_reach import HOW, Place, Step, calls_inside, chains_from
from kwik_migrate.convert.calls import CONSTRUCTORS
from kwik_migrate.convert.scopes import Received
from kwik_migrate.convert.uses import CallSite

if TYPE_CHECKING:
    from collections.abc import Collection, Iterator, Sequence

    from kwik_migrate.convert.analysis import Analysis
    from kwik_migrate.convert.blocking import BlockingCalls
    from kwik_migrate.convert.blocking_reach import Blocker, Chain, Reach
    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.sites import Code, Site
    from kwik_migrate.convert.symbols import FunctionInfo

WITH_RUN_BLOCKING = f"with `{names.RUN_BLOCKING}`"
THAT = "and `await run_blocking(...)` that"
MOVE = f"move the code that needs it to a function of its own, {THAT}"
ONE_THREAD = f"to one function without the session, so that one thread does all of it, {THAT}"
STRETCH = f"move each stretch between two awaits, with all its calls that block, {ONE_THREAD}"
LOOP = f"move the whole loop {ONE_THREAD}"
SPLIT = (
    "the loop also awaits: where a round needs the one before, `await run_blocking(...)` each call; "
    f"otherwise load the data first, and move what blocks {ONE_THREAD}"
)
SESSION = f"the session or context has to stay in the event loop: move what blocks to a function without it, {THAT}"
SESSION_IN = (
    "the session or context has to stay in the event loop: move what blocks out of `{}` to a function without it, "
    "`await run_blocking(...)` that in `{}`, and give `{}` what it returns"
)
SQLITE = (
    "a connection of `sqlite3` works only in the thread that made it: move all that uses it to one function, or one "
    f"for each side of an `await`, with a connection of its own that it commits (two transactions), {THAT}"
)
LAZY = "the values are made one by one, as they are read, and the thread has to read them"
NEXT = "the generator has to end in the thread, and no `StopIteration` can leave it, so `next` needs a default"
GENERATOR = f"a generator expression cannot await: give the thread a function that reads all of it, {THAT}"
WRAPPER = "give the decorator an `async def` wrapper for coroutine functions, which can `await run_blocking(...)`"
RUN_SYNC = "`run_sync` runs its function in the event loop: `await run_blocking(...)` before or after it"
TASK = "start a task of a coroutine that does `await run_blocking(...)`, and keep the task"
CALLBACK = f"a callback of the event loop cannot await: let it {TASK}"
SIGNAL = f"register it with `loop.add_signal_handler(...)`, and let it {TASK}"
APART: dict[str, str] = {"wrapper": WRAPPER, "run_sync": RUN_SYNC, "callback": CALLBACK, "signal": SIGNAL}
"""What to do where the function around the call does not wait for it."""

IN_HANDLER = (
    f"take it out of the handler: `{names.AFTER_COMMIT}(session, fn, ...)`, called in async code before the commit, "
    "runs `fn` in a thread after it; or `await run_blocking(fn, ...)` before or after the statement, "
    f"{WITH_RUN_BLOCKING}"
)
THROUGH_BRIDGE = (
    f"call the library through `await {names.BRIDGE_CALL}(session, library_call, ...)`, and use "
    f"`{names.BRIDGE_WAIT}(run_blocking({{}}))` in `{{}}`"
)
ALL_THAT_BLOCKS = "where `fn` has all that blocks and no session"
OUTSIDE = "nothing can wait in `{}`: do the work before or after it, in async code that does `await run_blocking(...)`"

NOT_BRIDGED = ("sqlalchemy", "logging", "json", "pydantic", "starlette", "fastapi")
"""The libraries that call their hooks where no call of the application is around them, or in a flush."""

READ_LATER = frozenset(
    {
        *("builtins.open", "pathlib.Path.open", "redis.Redis.pubsub.listen", "urllib.request.urlopen"),
        "urllib.request.OpenerDirector.open",
    }
)
"""The calls whose result is what blocks from there on, and has no entry."""
LAZY_METHODS = ("_iter", "iterdump")
"""How the names of the methods end that only make an iterator, those of a client of Redis among them."""
STREAM = "stream"
SQLITE_CONNECT = "sqlite3.connect"
SQLITE_CONNECTION, SQLITE_CURSOR = "sqlite3.Connection", "sqlite3.Cursor"
STAYS_IN_LOOP = (names.SESSION, names.ASYNC_SESSION, names.CONNECTION, names.ASYNC_CONNECTION, names.CONTEXT)

COMPREHENSIONS = (libcst.ListComp, libcst.SetComp, libcst.DictComp)
LOOPS = (libcst.For, libcst.While, *COMPREHENSIONS)
MAX_CALLEE = 60
"""How long the code of a callee may be to be repeated."""


class Fixes:
    """Says what to do about each call that blocks, given the way to it."""

    def __init__(self, analysis: Analysis, reach: Reach, blocking: BlockingCalls) -> None:
        """Read the code of the functions of ``reach`` for what they do besides."""
        self._symbols = analysis.facts.symbols
        self._reach = reach
        self._blocking = blocking
        code = analysis.facts.graph.code
        self._entered = {site.node for site in code.entered}
        self._receivers = code.receivers
        converted = analysis.await_sites.keys() | analysis.enter_sites.keys()
        self._waits = code.awaited | {
            site.node
            for site in (*code.calls, *code.entered)
            if CallSite(site.module, *astuple(self._symbols.span_of(site.module, site.anchor))) in converted
        }
        """Where a function awaits, once it is converted, or does something with a session."""
        self._shapes: dict[str, _Shape] = {}
        self._with_session = self._find_with_session(code)

    # -- what the functions do ---------------------------------------------------------------------------------

    def _find_with_session(self, code: Code) -> frozenset[str]:
        """Return the functions that get a session or context, or use one not made there; each use is a wait."""
        symbols = self._symbols
        found = {
            name
            for name, info in symbols.functions.items()
            for parameter in info.parameters
            if self._is_session(parameter.type or parameter.annotation)
            or (parameter.name in names.CONTEXT_NAMES and parameter.type is None)
        }
        used = [(site, site.node) for site in code.reads]
        used += [(site, site.node.func.value) for site in code.calls if isinstance(site.node.func, libcst.Attribute)]
        for site, node in used:
            if self._is_session(symbols.type_of(node, site.scope)):
                self._waits.add(site.node)
                if self._is_from_outside(node, site.scope):
                    found.add(site.caller)
        self._waits |= {site.node for site in code.calls if self._passes_session(site)}
        return frozenset(found)

    def _is_session(self, cls: str | None) -> bool:
        return cls is not None and any(self._symbols.is_subclass(cls, base) for base in STAYS_IN_LOOP)

    def _is_from_outside(self, node: libcst.BaseExpression, scope: Scope) -> bool:
        """Tell whether an object is not made in the function: it is a parameter, one of its parts, or a global."""
        root: libcst.CSTNode = node
        while isinstance(root, libcst.Attribute | libcst.Subscript | libcst.Call):
            root = root.func if isinstance(root, libcst.Call) else root.value
        bindings = scope.bindings.get(root.value, []) if isinstance(root, libcst.Name) else []
        return not bindings or any(isinstance(binding, Received) for binding in bindings)

    def _run_with(self, function: str) -> Collection[str]:
        """Return the functions that a thread runs when it is given one, itself included; a coroutine is not run."""
        return chains_from([function], self._reach.steps, self._reach.coroutines).keys()

    def _together(self, function: str, callee: str | None, place: Place) -> str | None:
        """
        Return what to do with a call that should share a thread with other work of ``function``, None for any other.

        It is a call of ``callee``, or one that blocks.
        """
        if function not in self._shapes:
            definitions = self._symbols.redefinitions.get(function, (self._symbols.functions[function],))
            self._shapes[function] = _Shape([info.node.body for info in definitions], self._waits)
        shape = self._shapes[function]
        steps = [step for step in self._reach.steps.get(function, ()) if step.place.how not in APART]
        steps = [step for step in steps if any(map(self._reach.blockers, self._run_with(step.callee)))]
        places = [place] if callee is None else [step.place for step in steps if step.callee == callee]
        if loops := [loop for one in places if (loop := shape.loop_around(one)) is not None]:
            return SPLIT if any(map(shape.waits_in, loops)) else LOOP
        others = [blocker.place for blocker in self._reach.blockers(function) if blocker.place.how not in APART]
        others += [step.place for step in steps]
        return STRETCH if any(shape.is_one_stretch(one, other) for one in places for other in others) else None

    # -- the code for the thread -------------------------------------------------------------------------------

    def _arguments(self, blocker: Blocker, place: Place, callee: str | None) -> str | None:
        """
        Return the arguments of ``run_blocking`` for a place, None when a thread has to run more than what is there.

        ``callee`` is the function that the place runs, None when it is the call that blocks.
        """
        call, info = place.call, None if callee is None else self._symbols.functions[callee]
        if call is None or place.how == "kept":
            return None
        if place.how in {"call", "implicit"}:
            is_whole = self._is_whole(blocker) if info is None else self._gives_result(place, info)
            if not is_whole:
                return None
        source = self._symbols.index.modules[place.module].wrapper.module.code_for_node(call.func)
        if "\n" in source or len(source) > MAX_CALLEE:
            return None
        is_generator = place.how == "call" and info is not None and info.is_generator
        is_lazy_method = place.how == "call" and info is None and blocker.target.endswith(LAZY_METHODS)
        if place.how == "lazy" or is_generator or is_lazy_method or self._reach.nexts.get(call) is call:
            return self._values(call, source, is_generator=is_generator)
        return f"{source}, ..." if call.args else source

    def _values(self, call: libcst.Call, source: str, *, is_generator: bool) -> str:
        """Return the arguments for a call of ``source`` that makes its values as they are read, or for ``next``."""
        reader = self._reach.nexts.get(call)
        if reader is not None and call in {reader, reader.args[0].value}:
            read = "..." if call is reader else f"{source}(...)"
            return "lambda: next(...)" if len(reader.args) > 1 else f"lambda: next({read}, None)"
        if reader is not None or (call in self._receivers and call not in self._reach.looped):
            return f"lambda: iter(list({source}(...)))"  # for code that may use ``next``
        return f"list, {source}(...)" if is_generator else f"lambda: list({source}(...))"

    def _is_whole(self, blocker: Blocker) -> bool:
        """Tell whether nothing is left to do for a call that blocks once a thread has run it."""
        call = blocker.site.node
        if not isinstance(call, libcst.Call) or call in self._entered or canonical(blocker.target) in READ_LATER:
            return False
        streams = any(
            arg.keyword is not None and arg.keyword.value == STREAM and getattr(arg.value, "value", "") == "True"
            for arg in call.args
        )
        return not streams and self._reach.all_blockers(blocker.function).keys().isdisjoint(calls_inside(call))

    @staticmethod
    def _gives_result(place: Place, info: FunctionInfo) -> bool:
        """Tell whether a place is a call that gives the result of a function, or makes an object."""
        is_made = place.how == "implicit" and info.node.name.value in CONSTRUCTORS
        return names.CONTEXT_MANAGER not in info.decorators and (place.how == "call" or is_made)

    # -- the fixes ---------------------------------------------------------------------------------------------

    def for_async(self, chain: Chain, blocker: Blocker) -> str:
        """Return what to do about a call that an ``async def`` leads to."""
        last = max(position for position, name in enumerate(chain) if name in self._reach.coroutines)
        return f"{self._advice(blocker, chain[last:])[1]}, {WITH_RUN_BLOCKING}"

    def for_hook(self, chain: Chain, blocker: Blocker) -> str:
        """Return what to do about a call in a method that a library calls, or in what this one calls."""
        first = chain[0]
        bases = external_bases(self._symbols.functions[first].class_name or "", self._symbols)
        if any(is_below(base, module) for base in bases for module in NOT_BRIDGED):
            return f"{OUTSIDE.format(first)}, {WITH_RUN_BLOCKING}"
        arguments, _ = self._advice(blocker, chain)
        fix = THROUGH_BRIDGE.format(arguments or "fn, ...", first)
        return f"{fix}, {WITH_RUN_BLOCKING}" if arguments else f"{fix}, {ALL_THAT_BLOCKS}, {WITH_RUN_BLOCKING}"

    def _advice(self, blocker: Blocker, chain: Chain) -> tuple[str | None, str]:
        """
        Return what the first function of a chain has to do, when it can await.

        The first value has the arguments of ``run_blocking``, for a call that can be given to a thread as it is.
        """
        first, *others = chain
        callee, where = (others[0], f" in `{first}`") if others else (None, "")
        place = blocker.place if callee is None else self._step(first, callee).place
        text = None
        if place.how in APART:
            text = APART[place.how]
        elif self._needs_connection(others, blocker):
            text = SQLITE
        elif callee is not None and not self._with_session.isdisjoint(self._run_with(callee)):
            return None, SESSION_IN.format(callee, first, callee.rpartition(".")[2])
        elif callee is None and self._passes_session(blocker.site):
            text = SESSION
        else:
            text = self._together(first, callee, place) or (GENERATOR if place.how == "generator" else None)
        arguments = self._arguments(blocker, place, callee) if text is None else None
        if arguments is None:
            return None, f"{text or MOVE}{where}"
        why = NEXT if arguments.endswith(", None)") else LAZY if arguments.startswith("lambda") else None
        return arguments, f"`await run_blocking({arguments})`{where}{f': {why}' if why else ''}"

    def _step(self, first: str, callee: str) -> Step:
        steps = [step for step in self._reach.steps[first] if step.callee == callee]
        return min(steps, key=lambda step: HOW.index(step.place.how))

    def _needs_connection(self, functions: Sequence[str], blocker: Blocker) -> bool:
        """
        Tell whether a call needs a connection of ``sqlite3`` that is not only for ``functions``, what a thread can run.

        That is so unless they make it, use it, and do not return it. A cursor that a generator yields stands for its
        rows, as in ``yield from cursor``.
        """
        if not is_below(canonical(blocker.target), SQLITE_CONNECT.partition(".")[0]):
            return False
        made = {canonical(other.target) for name in functions for other in self._reach.all_blockers(name).values()}
        if SQLITE_CONNECT not in made or made == {SQLITE_CONNECT}:
            return True
        info = self._symbols.functions[functions[0]]
        gives_rows = info.is_generator and names.CONTEXT_MANAGER not in info.decorators
        kept = {SQLITE_CONNECTION} if gives_rows else {SQLITE_CONNECTION, SQLITE_CURSOR}
        return not kept.isdisjoint(self._blocking.returned(functions[0]))

    def _passes_session(self, site: Site[libcst.BaseExpression]) -> bool:
        call = site.node
        return isinstance(call, libcst.Call) and any(
            self._is_session(self._symbols.type_of(arg.value, site.scope)) for arg in call.args
        )


class _Shape:
    """Knows the order in which a function does its work, where it waits meanwhile, and what it does repeatedly."""

    def __init__(self, bodies: Collection[libcst.CSTNode], waits: Collection[libcst.CSTNode]) -> None:
        """Read the definitions of the function, of which only one runs: the end of each counts as a wait."""
        self._order = {node: now for now, node in enumerate(node for body in bodies for node in _finished(body))}
        self._waited = [
            now
            for node, now in self._order.items()
            if node in waits
            or node in bodies
            or isinstance(node, libcst.Yield)
            or getattr(node, "asynchronous", None) is not None
            or (isinstance(node, libcst.With) and any(item.item in waits for item in node.items))
        ]
        self._loops = {node: self._time_of(node) for node in self._order if isinstance(node, LOOPS)}
        """When each loop runs, the inner ones first."""
        self._waited += [end for loop in self._loops.values() if self.waits_in(loop) for end in (loop[0], loop[-1])]

    def _time_of(self, loop: libcst.CSTNode) -> range:
        """Return when a loop does what it repeats: what a plain ``for`` goes through is there before."""
        is_plain = isinstance(loop, libcst.For) and loop.asynchronous is None
        first, *_ = nodes = [*_finished(loop.body if is_plain else loop)]  # type: ignore[attr-defined]
        return range(self._order[first], self._order[nodes[-1]] + 1)

    def loop_around(self, place: Place) -> range | None:
        """Return when the innermost loop or comprehension runs that repeats a place."""
        for node, loop in self._loops.items():
            is_inside = node in place.within or not isinstance(node, COMPREHENSIONS)
            if is_inside and self._order.get(place.node) in loop:
                return loop
        return None

    def waits_in(self, time: range) -> bool:
        """Tell whether the function waits for something meanwhile, so that a thread cannot do all of it."""
        return any(moment in time for moment in self._waited)

    def is_one_stretch(self, one: Place, other: Place) -> bool:
        """Tell whether a function gets from one of two places to the other without waiting in between."""
        if one.node is other.node or None in {one.node, other.node}:
            return False
        first, last = sorted(self._order.get(place.node, 0) for place in (one, other))
        return not self.waits_in(range(first, last + 1))


def _finished(node: libcst.CSTNode) -> Iterator[libcst.CSTNode]:
    """Yield the nodes of a piece of code as they are over, without the functions defined in it."""
    if not isinstance(node, libcst.FunctionDef):
        for child in node.children:
            yield from _finished(child)
        yield node
