"""
What to do about a call that blocks the event loop.

The blocking work goes to a thread, with ``kwik.concurrency.run_blocking``. The thread has to be given all of it:

- a call that only makes an iterator, opens a file or takes a lock leaves the rest to the event loop, and the next run
  of the tool sees nothing. The thread gets a function with all the work then;
- a function that has the session, or a context of kwik, cannot go: they belong to the event loop;
- several calls of a function, or one in a loop, go together, to one thread.

The ``await`` stands in the last ``async def`` on the way to the call. What the event loop, a signal, ``run_sync`` or a
library calls has another way, because nothing awaits it. Each text here was tried on running code.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.blocking import canonical, external_bases, is_below
from kwik_migrate.convert.blocking_reach import SETTER, Place, Step, calls_inside, plain
from kwik_migrate.convert.calls import CONSTRUCTORS
from kwik_migrate.convert.inference import PROPERTIES
from kwik_migrate.convert.scopes import Received

if TYPE_CHECKING:
    from collections.abc import Sequence

    from kwik_migrate.convert.blocking_reach import Blocker, Chain, Reach
    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.sites import Code, Site
    from kwik_migrate.convert.symbols import FunctionInfo, SymbolIndex

WITH_RUN_BLOCKING = f"with `{names.RUN_BLOCKING}`"
THAT = "and `await run_blocking(...)` that"
MOVE = f"move the code that needs it to a function of its own, {THAT}"
STEP = f"move the whole step to one function without the session, so that one thread does all of it, {THAT}"
IN_LOOP = "it is in a loop"
SEVERAL = "it has several calls that block"
SESSION = f"the session or context has to stay in the event loop: move what blocks to a function without it, {THAT}"
SESSION_IN = (
    "the session or context has to stay in the event loop: move what blocks out of `{}` to a function without it, "
    "`await run_blocking(...)` that in `{}`, and give `{}` what it returns"
)
SQLITE = (
    f"a connection of `sqlite3` works only in the thread that made it: move all that uses it to one function, {THAT}"
)
LAZY = "`{}` gives its values one by one, and the thread has to read them"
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
STAYS_IN_LOOP = (names.SESSION, names.ASYNC_SESSION, names.CONNECTION, names.ASYNC_CONNECTION, names.CONTEXT)

REPEATED = (libcst.ListComp, libcst.SetComp, libcst.DictComp)
ORDER = (
    *("call", "implicit", "called", "finishes", "lazy", "kept", "generator"),
    *("callback", "signal", "run_sync", "wrapper", "override"),
)
"""Of several places that run the same function, the first of these is told."""
MAX_CALLEE = 60
"""How long the code of a callee may be to be repeated."""


class Fixes:
    """Says what to do about each call that blocks, given the way to it."""

    def __init__(self, symbols: SymbolIndex, code: Code, reach: Reach) -> None:
        """Read the code of the functions of ``reach`` for what they do besides."""
        self._symbols = symbols
        self._reach = reach
        self._entered = {site.node for site in code.entered}
        self._shapes: dict[str, _Shape] = {}
        self._with_session = self._find_with_session(code)
        self._leading = self._find_leading()
        """The functions that a thread would have to run for what they, or those they call, block."""

    # -- what the functions do ---------------------------------------------------------------------------------

    def _find_with_session(self, code: Code) -> frozenset[str]:
        """Return the functions that get a session or context, or use one that they did not make."""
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
            if self._is_session(symbols.type_of(node, site.scope)) and self._is_from_outside(node, site.scope):
                found.add(site.caller)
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

    def _find_leading(self) -> set[str]:
        """Return the plain functions that block, or call one that does."""
        reach = self._reach
        found: set[str] = set()
        pending = [name for name in {*reach.steps, *reach.functions} if reach.blockers(name)]
        while pending:
            name = pending.pop()
            if name not in found and plain(name) not in reach.coroutines:
                found.add(name)
                pending += reach.callers.get(name, ())
        return found

    def _keeps_session(self, function: str) -> bool:
        """Tell whether a function, or one that it runs, has a session that it did not make."""
        seen: set[str] = set()
        pending = [function]
        while pending:
            name = pending.pop()
            if name in seen or plain(name) in self._reach.coroutines:
                continue
            if plain(name) in self._with_session:
                return True
            seen.add(name)
            pending += [step.callee for step in self._reach.steps.get(name, ())]
        return False

    def _reason_for_one_thread(self, function: str, callee: str | None, place: Place) -> str | None:
        """Return why a call of a function should not have a thread of its own: of ``callee``, or one that blocks."""
        if function not in self._shapes:
            self._shapes[function] = shape = _Shape()
            for info in self._symbols.redefinitions.get(plain(function), (self._info(function),)):
                info.node.body.visit(shape)
        shape = self._shapes[function]
        steps = [step for step in self._reach.steps.get(function, ()) if step.callee in self._leading]
        steps = [step for step in steps if step.place.how not in {*APART, "override"}]
        others = [step.place for step in steps] + [blocker.place for blocker in self._reach.blockers(function)]
        others = [other for other in others if other.how not in APART]
        places = [place] if callee is None else [step.place for step in steps if step.callee == callee]
        for one in places:
            if shape.repeats(one):
                return IN_LOOP
        is_several = any(shape.run_both(one, other) for one in places for other in others)
        return SEVERAL if is_several else None

    # -- the code for the thread -------------------------------------------------------------------------------

    def _arguments(self, blocker: Blocker, place: Place, callee: str | None) -> str | None:
        """
        Return the arguments of ``run_blocking`` for a place, None when a thread has to run more than what is there.

        ``callee`` is the function that the place runs, None when it is the call that blocks.
        """
        info = None if callee is None else self._info(callee)
        if info is not None and place.how == "implicit" and not PROPERTIES.isdisjoint(info.decorators):
            name = info.node.name.value
            return f'setattr, ..., "{name}", ...' if (callee or "").endswith(SETTER) else f'getattr, ..., "{name}"'
        is_whole = place.how != "kept"
        if is_whole and place.how in {"call", "implicit"}:
            is_whole = self._is_whole(blocker) if info is None else self._gives_result(place, info)
        source = self._source(place) if is_whole else None
        if source is None or place.call is None:
            return None
        if place.how == "call" and info is not None and info.is_generator:
            return f"list, {source}(...)"
        if self._is_lazy(blocker, place, callee):
            return f"lambda: list({source}(...))"
        return f"{source}, ..." if place.call.args else source

    def _source(self, place: Place) -> str | None:
        """Return the code of the callee of a place, None when it is too long to be repeated."""
        if place.call is None:
            return None
        code = self._symbols.index.modules[place.module].wrapper.module.code_for_node(place.call.func)
        return None if "\n" in code or len(code) > MAX_CALLEE else code

    def _is_lazy(self, blocker: Blocker, place: Place, callee: str | None) -> bool:
        is_method = place.how == "call" and callee is None and blocker.target.endswith(LAZY_METHODS)
        return place.how == "lazy" or is_method

    def _is_whole(self, blocker: Blocker) -> bool:
        """Tell whether nothing is left to do for a call that blocks once a thread has run it."""
        call = blocker.site.node
        if not isinstance(call, libcst.Call) or call in self._entered or canonical(blocker.target) in READ_LATER:
            return False
        streams = any(
            arg.keyword is not None and arg.keyword.value == STREAM and getattr(arg.value, "value", "") == "True"
            for arg in call.args
        )
        return not streams and self._reach.targets(blocker.function).keys().isdisjoint(calls_inside(call))

    @staticmethod
    def _gives_result(place: Place, info: FunctionInfo) -> bool:
        """Tell whether a place is a call that gives the result of a function, or makes an object."""
        is_made = place.how == "implicit" and info.node.name.value in CONSTRUCTORS
        return names.CONTEXT_MANAGER not in info.decorators and (place.how == "call" or is_made)

    def _info(self, function: str) -> FunctionInfo:
        return self._symbols.functions[plain(function)]

    # -- the fixes ---------------------------------------------------------------------------------------------

    def for_async(self, chain: Chain, blocker: Blocker) -> str:
        """Return what to do about a call that an ``async def`` leads to."""
        last = max(position for position, name in enumerate(chain) if plain(name) in self._reach.coroutines)
        return f"{self._advice(blocker, chain[last:])[1]}, {WITH_RUN_BLOCKING}"

    def for_hook(self, chain: Chain, blocker: Blocker) -> str:
        """Return what to do about a call in a method that a library calls, or in what this one calls."""
        first = chain[0]
        bases = external_bases(self._info(first).class_name or "", self._symbols)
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
        reason = self._reason_for_one_thread(first, callee, place)
        text = None
        if place.how in APART:
            text = APART[place.how]
        elif self._needs_connection(others or [first], blocker):
            text = SQLITE
        elif callee is not None and self._keeps_session(callee):
            return None, SESSION_IN.format(plain(callee), first, self._info(callee).node.name.value)
        elif callee is None and self._passes_session(blocker.site):
            text = SESSION
        elif reason is not None:
            return None, f"{STEP}{where}: {reason}"
        elif place.how == "generator":
            text = GENERATOR
        arguments = self._arguments(blocker, place, callee) if text is None else None
        if arguments is None:
            return None, f"{text or MOVE}{where}"
        why = f": {LAZY.format(self._source(place))}" if self._is_lazy(blocker, place, callee) else ""
        return arguments, f"`await run_blocking({arguments})`{where}{why}"

    def _step(self, first: str, callee: str) -> Step:
        steps = [step for step in self._reach.steps[first] if step.callee == callee]
        return min(steps, key=lambda step: ORDER.index(step.place.how))

    def _needs_connection(self, functions: Sequence[str], blocker: Blocker) -> bool:
        """Tell whether the ``functions`` do not both make and use the connection of ``sqlite3`` of a call."""
        if not is_below(canonical(blocker.target), SQLITE_CONNECT.partition(".")[0]):
            return False
        made = {canonical(target) for name in functions for target in self._reach.targets(name).values()}
        return SQLITE_CONNECT not in made or made == {SQLITE_CONNECT}

    def _passes_session(self, site: Site[libcst.BaseExpression]) -> bool:
        call = site.node
        return isinstance(call, libcst.Call) and any(
            self._is_session(self._symbols.type_of(arg.value, site.scope)) for arg in call.args
        )


class _Shape(libcst.CSTVisitor):
    """Knows what a function runs again and again, and what it never runs both of."""

    def __init__(self) -> None:
        super().__init__()
        self._order: dict[libcst.CSTNode, int] = {}
        self._repeated: set[libcst.CSTNode] = set()
        self._depth = 0
        self._branches: dict[libcst.CSTNode, dict[libcst.If, tuple[str, bool]]] = {}
        """For each node, the branches it is in, and whether each leaves the function at its end."""
        self._inside: dict[libcst.If, tuple[str, bool]] = {}

    def repeats(self, place: Place) -> bool:
        """Tell whether a place is in a loop or a comprehension."""
        in_comprehension = any(isinstance(node, REPEATED) for node in place.within)
        return in_comprehension or place.node in self._repeated

    def run_both(self, one: Place, other: Place) -> bool:
        """Tell whether one call of the function may run two places."""
        nodes = sorted((node for node in (one.node, other.node) if node is not None), key=self._order.__getitem__)
        if one.node is other.node or len(nodes) == 1:
            return False
        first, second = (self._branches[node] for node in nodes)
        return not any(
            second[test][0] != branch if test in second else leaves for test, (branch, leaves) in first.items()
        )

    def on_visit(self, node: libcst.CSTNode) -> bool:
        self._order[node] = len(self._order)
        self._branches[node] = dict(self._inside)
        if self._depth:
            self._repeated.add(node)
        return super().on_visit(node)

    def visit_For_body(self, node: libcst.For) -> None:  # noqa: ARG002
        self._depth += 1

    def leave_For_body(self, node: libcst.For) -> None:  # noqa: ARG002
        self._depth -= 1

    def visit_While_test(self, node: libcst.While) -> None:  # noqa: ARG002
        self._depth += 1

    def leave_While_test(self, node: libcst.While) -> None:  # noqa: ARG002
        self._depth -= 1

    def visit_While_body(self, node: libcst.While) -> None:  # noqa: ARG002
        self._depth += 1

    def leave_While_body(self, node: libcst.While) -> None:  # noqa: ARG002
        self._depth -= 1

    def visit_If_body(self, node: libcst.If) -> None:
        self._inside[node] = "body", _leaves(node.body)

    def leave_If_body(self, node: libcst.If) -> None:
        del self._inside[node]

    def visit_If_orelse(self, node: libcst.If) -> None:
        self._inside[node] = "orelse", isinstance(node.orelse, libcst.Else) and _leaves(node.orelse.body)

    def leave_If_orelse(self, node: libcst.If) -> None:
        del self._inside[node]


def _leaves(block: libcst.BaseSuite) -> bool:
    """Tell whether a block ends by leaving the function."""
    last = block.body[-1]
    statement = last.body[-1] if isinstance(last, libcst.SimpleStatementLine) else last
    return isinstance(statement, libcst.Return | libcst.Raise)
