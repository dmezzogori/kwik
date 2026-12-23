"""
What the event loop of an application runs, and how it gets there: the way from an ``async def`` to a blocking call.

It is a graph of functions, made from the calls of the project (``graph``) with these differences:

- what a thread runs is left out, and so is what nothing is known to run: a lambda counts only where what gets it is
  known to call it. What runs at the exit of the process is left out too;
- a method of an object that no type shows is followed by where the object was made (``BlockingCalls.classes``);
- a function under a decorator of the project runs where the wrapper runs it, maybe in a thread. When it is not known
  what a decorator does, a call that is awaited does not run the function: a plain one gives nothing to await;
- a lambda that handles an event has a name of its own;
- a method that takes the place of another one runs only for an object that may be of a class with it. What a method
  calls on its own object keeps the class that the object was first known by.

Every step has its ``Place``, which says what can be given to a thread instead.
"""

from __future__ import annotations

from dataclasses import astuple, dataclass, replace
from functools import cached_property
from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.calls import CONSTRUCTORS, MANAGERS
from kwik_migrate.convert.inference import PROPERTIES, argument, without_subscript
from kwik_migrate.convert.resolve import is_transparent, run_sync_callback
from kwik_migrate.convert.roots import ALREADY_ASYNC, FIXTURE, KEEP_SYNC, TEST
from kwik_migrate.convert.scopes import LOCALS, Assigned, Received
from kwik_migrate.convert.scripts import entry_points, find_commands, gets_command, is_in_main
from kwik_migrate.convert.several import SeveralClasses
from kwik_migrate.convert.symbols import FunctionInfo
from kwik_migrate.convert.uses import CallSite

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence

    from kwik_migrate.convert.analysis import Analysis
    from kwik_migrate.convert.blocking import BlockingCalls
    from kwik_migrate.convert.calls import CallEdge, ValueReference
    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.sites import Site

THREAD, EXIT, LISTEN = "thread", "exit", "listen"
HOW = (
    *("call", "implicit", "called", "finishes", "lazy", "kept", "generator", "callback", "signal", "run_sync"),
    *("wrapper", "override", LISTEN, THREAD, EXIT),
)
"""
How something is run; of several ways, the first one counts.

``call``: by a call of it. ``implicit``: without one, as a property. ``wrapper``: by a decorator. ``override``: by the
method it takes the place of. The others are for a function, lambda or generator expression that is given to a call:
``finishes`` when it has run once that call is over, ``lazy`` when it runs as the result is read, ``kept`` when an
object keeps it, ``callback`` when the event loop calls it later, ``signal`` when a signal does, ``run_sync`` with the
sync session. A lambda in a variable is ``called``, and nothing says what reads a ``generator`` expression. The last
three are no steps: an event runs it, another thread, or nothing in the event loop.
"""

CONSUMERS: dict[str, tuple[str, int | None, *tuple[str, ...]]] = {
    **dict.fromkeys(("builtins.max", "builtins.min", "builtins.sorted", "sort"), ("finishes", None, "key")),
    **dict.fromkeys(("json.dump", "json.dumps"), ("finishes", None, "default")),
    **dict.fromkeys(
        ("json.load", "json.loads"),
        ("finishes", None, "object_hook", "object_pairs_hook", "parse_float", "parse_int", "parse_constant"),
    ),
    **dict.fromkeys(("re.sub", "re.subn"), ("finishes", 1, "repl")),
    "functools.reduce": ("finishes", 0, "function"),
    **dict.fromkeys(("builtins.filter", "builtins.iter", "builtins.map"), ("lazy", 0, "")),
    **{f"itertools.{name}": ("lazy", 0, "") for name in ("dropwhile", "filterfalse", "starmap", "takewhile")},
    "itertools.accumulate": ("lazy", 1, "func"),
    "itertools.groupby": ("lazy", 1, "key"),
    **dict.fromkeys(("functools.cmp_to_key", "collections.defaultdict"), ("kept", 0, "")),
    "sqlalchemy.Column": ("kept", None, "default"),
    **dict.fromkeys(("add_done_callback", "call_soon", "call_soon_threadsafe"), ("callback", 0, "callback")),
    **dict.fromkeys(("call_at", "call_later"), ("callback", 1, "callback")),
    "signal.signal": ("signal", 1, "handler"),
    names.EVENT_LISTEN: (LISTEN, 2, "fn"),
    **dict.fromkeys(("atexit.register", "weakref.finalize"), (EXIT, None, "")),
}
"""How a function, or a method of any object, runs a function that it is given, and as which argument it takes it."""

READERS = names.GENERATOR_CONSUMERS | {"builtins.bytes", "builtins.frozenset", "builtins.next", "collections.deque"}
"""The functions that read a generator before they return; ``str.join`` is another."""

KNOWN_DECORATORS = names.CACHES | names.COROUTINE_DECORATORS | PROPERTIES | {names.CONTEXT_MANAGER}
"""The decorators of libraries that run the function where they are called."""

STARTERS = names.LOOP_STARTERS | names.RUNNER_CALLS | {names.RUN_UNTIL_COMPLETE}
"""What starts an event loop, by its name or the method of a loop."""
AT_ONCE = frozenset(f"asyncio.{name}" for name in ("as_completed", "create_task", "ensure_future", "gather", "wait"))
AT_ONCE_METHODS = frozenset({"create_task", "ensure_future", "run_forever", "serve", "serve_forever", "start_soon"})
"""What gives an event loop more than one thing to do, by its name or as a method: of a loop, a group or a server."""
INLINE = (libcst.Lambda, libcst.GeneratorExp, libcst.Call)

Chain = tuple[str, ...]
"""Functions that call each other, from the one that runs in the event loop."""


@dataclass(frozen=True, eq=False)
class Place:
    """
    A place in the code of a function that runs something.

    ``call`` is what a thread could run in its place: the call itself, or the one that is given the function, lambda or
    generator expression. ``within`` has the lambdas and comprehensions around ``node``.
    """

    how: str
    module: str = ""
    node: libcst.CSTNode | None = None
    call: libcst.Call | None = None
    within: tuple[libcst.BaseExpression, ...] = ()


@dataclass(frozen=True, eq=False)
class Step:
    """
    A function that another one runs.

    ``of`` is the class that the object of a method is known to be of, ``SAME`` for the object of the method that runs
    it, and empty when neither is known. ``super()`` runs a method that ``is_exact``, whatever class has another one.
    """

    callee: str
    place: Place
    of: str = ""
    is_exact: bool = False


SAME = "self"
State = tuple[str, str, bool]
"""
A function with the class of its object, empty when that is not known, and whether it runs for such an object: a method
that another one always takes the place of does not, and only leads to that one.
"""


@dataclass(frozen=True, eq=False)
class Blocker:
    """A call that blocks, or a ``with`` that does, in ``function``; ``target`` is the name of what it runs."""

    function: str
    site: Site[libcst.BaseExpression]
    target: str
    place: Place


def chains_from(
    starts: Iterable[str],
    steps: Mapping[str, Sequence[Step]],
    without: Collection[str],
    after: Callable[[State, Step], State | None],
) -> dict[str, Chain]:
    """
    Return the functions that ``starts`` lead to, each with its shortest chain, the first by name of several.

    ``after`` gives the state that a step leads to from another one, None when it is not taken there.
    """
    level: dict[State, Chain] = {(name, "", True): (name,) for name in starts if name not in without}
    found: dict[str, Chain] = {name: chain for (name, *_), chain in level.items()}
    seen = {*level}
    while level:
        following: dict[State, Chain] = {}
        for state, chain in level.items():
            for step in steps.get(state[0], ()):
                reached = after(state, step)
                if reached is not None and reached not in seen and step.callee not in without:
                    longer = (*chain, step.callee)
                    following[reached] = min(longer, following.get(reached, longer))
        for (name, _, is_run), chain in sorted(following.items(), key=lambda item: item[1]):
            if is_run:
                found.setdefault(name, chain)
        seen |= following.keys()
        level = following
    return found


def _closure(starts: Iterable[str], called: Mapping[str, Iterable[str]]) -> set[str]:
    found: set[str] = set()
    pending = list(starts)
    while pending:
        name = pending.pop()
        if name not in found:
            found.add(name)
            pending += called.get(name, ())
    return found


class Reach:
    """The code of the application, function by function, with what each runs in its own thread."""

    def __init__(self, analysis: Analysis, blocking: BlockingCalls) -> None:
        """Read the calls of the project of ``analysis``."""
        self._facts = facts = analysis.facts
        self._symbols = symbols = facts.symbols
        self._graph = facts.graph
        self._code = code = facts.graph.code
        self.blocking = blocking
        self.coroutines = analysis.to_async | {info.name for info in symbols.function_of.values() if info.is_async}
        """The functions that are ``async def`` after the conversion, in one of their definitions at least."""
        self._mixed = self.coroutines - analysis.to_async - facts.asynchronous
        """Those of them that another definition has as a plain one."""
        self.tests = frozenset(name for name in symbols.functions if facts.is_test_code(name))
        self._given = self._find_given()
        """What each lambda, generator expression and call that is an argument is given to, and what that does."""
        self.nexts = {
            node: site.node
            for site in code.calls
            if symbols.resolve(site.node.func, site.scope) == "builtins.next"
            for arg in site.node.args[:1]
            for node in (site.node, *self._inline(arg.value, site.scope))
        }
        """The calls of ``next``, each by itself and by the calls that make what it reads, also in a variable."""
        self.looped = {
            arg.value for site in code.calls if self._reads_all(site.node, site.scope) for arg in site.node.args
        }
        """What is given to a function that is known to loop over it, or to ``next``."""
        self.lambdas = {self._name_of(node): site for node, (how, site) in self._given.items() if how == LISTEN}
        """The lambdas that handle an event, by the names they have here, with the call of ``listen``."""
        self._several = SeveralClasses(symbols, code)
        self._runs_for: dict[tuple[str, str], bool] = {}
        self.steps: dict[str, list[Step]] = {}
        """What each function runs, without what a thread does."""
        self._add_edges()
        self._add_references()
        self._add_objects()
        self._read_decorators()
        self.callers: dict[str, list[str]] = {}
        for caller, steps in self.steps.items():
            for step in steps:
                self.callers.setdefault(step.callee, []).append(caller)
        self._entered = self._by_function(code.entered)
        self._calls = self._by_function(code.calls)
        self._found: dict[str, dict[libcst.CSTNode, Blocker]] = {}
        self.starts = self._find_starts()
        """The ``async def`` functions that the event loop runs, whoever calls them."""

    @cached_property
    def running(self) -> dict[str, Chain]:
        """What async code runs in its own thread, function by function, each with its shortest chain."""
        return self.chains(self.starts, self._facts.excluded | self.blocking.functions)

    def chains(self, starts: Iterable[str], without: Collection[str]) -> dict[str, Chain]:
        """Return what some functions run, each with its shortest chain; those in ``without`` are not entered."""
        return chains_from(starts, self.steps, without, self._after)

    def _after(self, state: State, step: Step) -> State | None:
        """Return where a step leads to from a function that runs, or is passed, for an object of some class."""
        _, cls, is_run = state
        if step.place.how == "override":
            return (step.callee, cls, True) if self._has(cls, step.callee) else None
        if not is_run:
            return None
        cls = cls if step.of == SAME or step.place.how == "wrapper" else step.of
        return step.callee, cls, step.is_exact or self._has(cls, step.callee)

    def _has(self, cls: str, function: str) -> bool:
        """Tell whether an object known to be of a class may run a method, and not another one in its place."""
        info = self._symbols.functions[function]
        if not cls or info.class_name is None:
            return True
        if (cls, function) not in self._runs_for:
            own = {self._symbols.find_method(one, info.node.name.value) for one in self._symbols.family(cls)}
            self._runs_for[cls, function] = function in own or None in own
        return self._runs_for[cls, function]

    @cached_property
    def given_to_threads(self) -> frozenset[str]:
        """The functions that something runs in another thread, whoever else calls them."""
        given = (ref.function for ref in self._graph.references if self._is_given(ref, THREAD))
        return frozenset(edge.callee for edge in self._graph.edges if edge.kind == "thread").union(given)

    def _is_given(self, ref: ValueReference, how: str) -> bool:
        """Tell whether what gets a function that is named runs it in one of the ways of ``HOW``."""
        scope = self._symbols.scope_named(ref.holder, ref.module, ref.span)
        return ref.receiver is not None and self.how_given(ref.receiver, scope) == how

    def _with_called(self, functions: Iterable[str]) -> set[str]:
        """Return some functions with all that they call."""
        return _closure(functions, {name: [step.callee for step in steps] for name, steps in self.steps.items()})

    @cached_property
    def in_threads(self) -> frozenset[str]:
        """Those of them that the event loop does not run as well, with all that they call."""
        return frozenset(self._with_called(self.given_to_threads) - self.running.keys())

    @cached_property
    def by_threads(self) -> frozenset[str]:
        """
        What runs in another thread, whoever else calls it: those of them that stay sync, with all that they call.

        The conversion awaits a coroutine in the place of its thread, or an entry says to do so.
        """
        return frozenset(self._with_called(self.given_to_threads - self.coroutines))

    def runs(self, site: Site[libcst.BaseExpression]) -> bool:
        """Tell whether async code runs a place in its own thread, as far as that is known."""
        if self._is_other_definition(site) or (located := self._locate(site, site.caller, "call")) is None:
            return False
        return located[0] in self.running and located[0] not in self._elsewhere

    # -- where code runs ---------------------------------------------------------------------------------------

    def _find_given(self) -> dict[libcst.CSTNode, tuple[str, Site[libcst.Call]]]:
        found: dict[libcst.CSTNode, tuple[str, Site[libcst.Call]]] = {}
        for site in self._code.calls:
            for node, how in self._gets(site):
                if node not in found or HOW.index(how) < HOW.index(found[node][0]):
                    found[node] = how, site
        return found

    def _gets(self, site: Site[libcst.Call]) -> Iterator[tuple[libcst.BaseExpression, str]]:
        """Yield the lambdas, generator expressions and calls that a call gets, or calls itself, with what it does."""
        call, scope = site.node, site.scope
        for node in self._inline(call.func, scope):
            if isinstance(node, libcst.Lambda):
                yield node, "called"
        how = self.how_given(call, scope)
        callback = run_sync_callback(call, module=site.module, function=site.owner, symbols=self._symbols)
        for node in (node for arg in call.args for node in self._inline(arg.value, scope)):
            if callback is not None and callback.callback is node:
                yield node, "run_sync"
            elif how is not None:
                yield node, how
            elif isinstance(node, libcst.GeneratorExp) and self._reads_all(call, scope):
                yield node, "finishes"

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

    def _consumer(self, call: libcst.Call, scope: Scope) -> tuple[str | None, int | None, *tuple[str, ...]]:
        """Return how a call runs a function that it is given, None when that is not known, and which argument it is."""
        name = self._symbols.resolve(call.func, scope) or ""
        method = call.func.attr.value if isinstance(call.func, libcst.Attribute) else ""
        is_reader = any(self._symbols.is_subclass(name, reader) for reader in names.READ_IN_THREAD)
        if is_reader or name in names.THREADS or method in names.THREAD_METHODS:
            return THREAD, None, ""
        found = CONSUMERS.get(name) or CONSUMERS.get(method)
        if found is not None and (name != "builtins.iter" or len(call.args) > 1):  # with one, it calls nothing
            return found
        is_of_package = name.startswith((*names.SYNC_CONSUMER_PACKAGES, "dataclasses.field"))
        return "kept" if is_of_package and method != names.RUN_SYNC else None, None, "default_factory"

    def how_given(self, call: libcst.Call, scope: Scope) -> str | None:
        """
        Return what a call does with a function or generator that it is given, None when that is not known.

        What it makes of one that it does not run itself may be for a thread to read, and then that is what counts.
        """
        how, *_ = self._consumer(call, scope)
        outer = self._code.receivers.get(call)
        if how not in {None, "lazy"} or outer is None or self._reads_all(call, scope):
            return how
        is_for_thread = self.how_given(outer, scope) == THREAD
        readers = [info for info in self._symbols.functions_behind(call.func, scope) if not info.is_generator]
        is_read_here = readers or self._symbols.classes_named(call.func, scope)
        return THREAD if is_for_thread and not is_read_here else how

    def given(self, site: Site[libcst.Call]) -> str | None:
        """Return the name of the function of a library that blocks and that a call is given to run."""
        _, position, *keywords = self._consumer(site.node, site.scope)
        given = [argument(site.node, position, keyword) for keyword in keywords]
        found = (self.blocking.named(function, site.scope) for function in given if function is not None)
        return next(filter(None, found), None)

    def is_apart(self, spot: Site[libcst.Call] | CallEdge, *, is_open: bool) -> bool:
        """
        Tell whether a place is in a lambda that another thread runs, or that runs at the exit of the process.

        One that nothing in sight is known to run counts as well, unless that ``is_open``.
        """
        kinds = [self._given.get(one, (None, None))[0] for one in spot.within if isinstance(one, libcst.Lambda)]
        return any(kind in {THREAD, EXIT} or (kind is None and not is_open) for kind in kinds)

    def _reads_all(self, call: libcst.Call, scope: Scope) -> bool:
        """Tell whether a call reads a generator before it returns."""
        is_join = isinstance(call.func, libcst.Attribute) and call.func.attr.value == "join"
        return is_join or self._symbols.resolve(call.func, scope) in READERS

    def _name_of(self, node: libcst.CSTNode) -> str:
        """Return a name for a lambda that handles an event, which no function has."""
        site = self._given[node][1]
        span = self._symbols.span_of(site.module, node)
        return f"{site.caller}.<lambda:{span.line}:{span.column}>"

    def _locate(
        self,
        spot: Site[libcst.BaseExpression] | CallEdge | ValueReference,
        caller: str,
        how: str,
        receiver: libcst.Call | None = None,
    ) -> tuple[str, Place] | None:
        """
        Return the function that runs a place, and what it is there; None for what the event loop may not run.

        In a lambda or generator expression, it is what the call does that gets the outermost one.
        """
        call = spot.node if isinstance(spot.node, libcst.Call) else receiver
        function, found = caller, None
        for outer in spot.within:
            kind, site = self._given.get(outer, (None, None))
            if kind in {THREAD, EXIT} or (kind is None and isinstance(outer, libcst.Lambda)):
                return None
            if kind == LISTEN:
                function = self._name_of(outer)
            elif isinstance(outer, libcst.Lambda | libcst.GeneratorExp) and found is None:
                found = kind or "generator", None if site is None else site.node
        how, call = found or (how, call)
        return function, Place(how, spot.module, spot.node, call, spot.within)

    # -- the steps ---------------------------------------------------------------------------------------------

    def _add(self, located: tuple[str, Place] | None, callee: str, of: str = "", *, is_exact: bool = False) -> None:
        if located is not None and callee in self._symbols.functions and callee not in self.tests:
            self.steps.setdefault(located[0], []).append(Step(callee, located[1], of, is_exact))

    def _object_of(self, edge: CallEdge) -> tuple[str, bool]:
        """Return the class of the object that a call runs a method on, as ``Step`` has it, and whether it is exact."""
        symbols, scope = self._symbols, self._symbols.scope_named(edge.caller, edge.module, edge.span)
        if edge.callee.startswith(f"{edge.caller}.{LOCALS}."):
            return SAME, False  # a function in the method, which may use its object
        func = edge.node.func if isinstance(edge.node, libcst.Call) else edge.node
        if isinstance(edge.node, libcst.Call) and edge.callee.rpartition(".")[2] in CONSTRUCTORS:
            made = symbols.resolve(without_subscript(func), scope) or ""
            if made in symbols.classes:
                return made, False
        if not isinstance(func, libcst.Attribute):
            return "", False
        if symbols.super_class(func.value, scope) is not None:
            return SAME, True
        binder = symbols.possible_bindings(func.value.value, scope)[0] if isinstance(func.value, libcst.Name) else None
        if binder is not None and binder.self_name == func.value.value:  # type: ignore[attr-defined]
            return SAME, False
        cls = symbols.type_of(func.value, scope) or ""
        is_one = self._several.classes(func.value, scope) <= {*symbols.family(cls)}
        return (cls if cls in symbols.classes and is_one else ""), False

    def _is_read_elsewhere(self, node: libcst.CSTNode, callee: str) -> bool:
        """Tell whether a call only makes a generator, for a thread to read."""
        is_given = self._given.get(node, ("", None))[0] == THREAD
        return is_given and self._symbols.functions[callee].is_generator

    def _add_edges(self) -> None:
        for edge in self._graph.edges:
            is_elsewhere = edge.kind == "thread" or self._is_read_elsewhere(edge.node, edge.callee)
            if edge.module not in self._facts.test_modules and not is_elsewhere:
                how = edge.kind if edge.kind in {"implicit", "run_sync"} else "call"
                of, is_exact = self._object_of(edge)
                self._add(self._locate(edge, edge.caller, how), edge.callee, of, is_exact=is_exact)

    def _add_references(self) -> None:
        """Add the functions that are given to what calls them."""
        for ref in self._graph.references:
            if ref.module in self._facts.test_modules or ref.receiver is None:
                continue
            how = self.how_given(ref.receiver, self._symbols.scope_named(ref.holder, ref.module, ref.span))
            if how not in {None, THREAD, EXIT, LISTEN}:
                self._add(self._locate(ref, ref.holder, how or "", ref.receiver), ref.function)

    def _add_objects(self) -> None:
        """Add the methods of the objects that no type shows."""
        for site in self._code.calls:
            if isinstance(func := site.node.func, libcst.Attribute):
                for method in self._methods(site, func.value, (func.attr.value,)):
                    if not self._is_read_elsewhere(site.node, method):
                        self._add(self._locate(site, site.caller, "call"), method)
        for site in self._code.entered:
            for method in self._methods(site, site.node, MANAGERS):
                self._add(self._locate(site, site.caller, "implicit"), method)
        for site in self._code.reads:
            for method in self._methods(site, site.node.value, (site.node.attr.value,)):
                if not PROPERTIES.isdisjoint(self._symbols.functions[method].decorators):
                    self._add(self._locate(site, site.caller, "implicit"), method)

    def _methods(
        self, site: Site[libcst.BaseExpression], node: libcst.BaseExpression, wanted: Sequence[str]
    ) -> list[str]:
        """Return the methods of the project that an object without a type may have by some names."""
        if site.is_quoted or site.module in self._facts.test_modules or self.blocking.is_typed(node, site.scope):
            return []
        classes = self.blocking.classes(node, site.scope)
        found = (self._symbols.find_method(cls, name) for cls in classes for name in wanted)
        return [method for method in found if method is not None and method in self._symbols.functions]

    # -- decorators --------------------------------------------------------------------------------------------

    def _read_decorators(self) -> None:
        """Take out what a decorator runs in a thread, or may not run at all, and add wrappers and overrides."""
        wrappers = {wrapper for found in self._graph.wrappers.values() for wrapper in found}
        runs = {wrapper: self._read_wrapper(wrapper) for wrapper in wrappers - self.tests}
        where = {
            name: self._where_run(info, [runs.get(wrapper) for wrapper in self._graph.wrappers.get(name, ())])
            for name, info in self._symbols.functions.items()
            if info.decorators and name not in self.tests and name not in self.coroutines
        }
        self._elsewhere = {name for name, place in where.items() if place == THREAD}
        """The functions that a decorator runs in a thread."""
        awaited = {site.node for site in self._code.calls if self.blocking.gives_coroutine(site)}
        self.steps = {
            name: [step for step in steps if where.get(step.callee, "") is not None or step.place.node not in awaited]
            for name, steps in self.steps.items()
            if name not in self._elsewhere
        }
        for name in self._symbols.functions.keys() - self.tests:
            others = [(other, "override") for other in self._graph.overrides.get(name, ())]
            others += [(other, "wrapper") for other in self._wrappers_of(name)]
            for other, how in others:
                if other not in self.tests:
                    self.steps.setdefault(name, []).append(Step(other, Place(how)))

    def _wrappers_of(self, name: str) -> list[str]:
        """Return what decorators put in the place of a function, without what is for the other kind of function."""
        found = self._graph.wrappers.get(name, ())
        is_async = bool(found) and name in self.coroutines
        idle = self._facts.uses.decorators.of(self._symbols.functions[name]).idle if is_async else ()
        return [wrapper for wrapper in found if wrapper not in idle]

    def _where_run(self, info: FunctionInfo, wrappers: Collection[str | None]) -> str | None:
        """Return ``THREAD`` when a decorator runs a function in one, and None when it is not known what it does."""
        if THREAD in wrappers or not names.THREADS.isdisjoint(info.decorators):
            return THREAD
        is_known = all(
            is_transparent(decorator, self._symbols)
            or decorator in KNOWN_DECORATORS
            or decorator in self._symbols.functions
            for decorator in info.decorators
        )
        return "" if is_known and None not in wrappers else None

    def _read_wrapper(self, wrapper: str) -> str | None:
        """Return where a wrapper runs what it is around: ``THREAD``, None when that is not known, or an empty text."""
        decorator = self._symbols.raw_functions[self._symbols.functions[wrapper].scope].enclosing
        inside = f"{decorator.name}.{LOCALS}."
        own = {name: [s.callee for s in steps if s.callee.startswith(inside)] for name, steps in self.steps.items()}
        reached = _closure([wrapper], own)
        is_elsewhere = False
        for site in self._code.calls:
            if not site.caller.startswith(inside):
                continue
            if self._is_parameter(site.node.func, site.scope, decorator):
                located = self._locate(site, site.caller, "call")
                if located is not None and located[0] in reached:
                    return ""
                is_elsewhere = True  # in a function or lambda that only a thread runs
            elif self.how_given(site.node, site.scope) == THREAD:
                is_elsewhere = is_elsewhere or self._gets_parameter(site.node, site.scope, decorator)
        return THREAD if is_elsewhere else None

    def _gets_parameter(self, call: libcst.Call, scope: Scope, decorator: Scope) -> bool:
        return any(
            self._is_parameter(arg.value, scope, decorator)
            or (isinstance(arg.value, libcst.Call) and self._gets_parameter(arg.value, scope, decorator))
            for arg in call.args
        )

    def _is_parameter(self, node: libcst.BaseExpression, scope: Scope, decorator: Scope) -> bool:
        """Tell whether a name is a parameter of the decorator, in a function that it defines."""
        if not isinstance(node, libcst.Name):
            return False
        binder, bindings = self._symbols.possible_bindings(node.value, scope)
        return binder is decorator and any(isinstance(binding, Received) for binding in bindings)

    # -- what blocks -------------------------------------------------------------------------------------------

    def _by_function[Node: libcst.BaseExpression](
        self, sites: Iterable[Site[Node]]
    ) -> dict[str, list[tuple[Site[Node], Place]]]:
        found: dict[str, list[tuple[Site[Node], Place]]] = {}
        for site in sites:
            if site.module in self._facts.test_modules or self._is_other_definition(site):
                continue
            if (located := self._locate(site, site.caller, "call")) is not None:
                found.setdefault(located[0], []).append((site, located[1]))
        return found

    def _is_other_definition(self, site: Site[libcst.BaseExpression]) -> bool:
        """Tell whether code is in the plain one of several definitions of a function, when another is async."""
        return isinstance(site.owner, FunctionInfo) and site.owner.name in self._mixed and not site.owner.is_async

    def all_blockers(self, function: str) -> dict[libcst.CSTNode, Blocker]:
        """Return what blocks in the code of a function, also what makes the object of a method that does."""
        if function not in self._found:
            self._found[function] = {} if function in self._elsewhere else self._find_blockers(function)
        return self._found[function]

    def blockers(self, function: str) -> list[Blocker]:
        """Return what blocks in the code of a function, with one call for an object that is made and used at once."""
        found = self.all_blockers(function)
        inner = {node for call in found for node in calls_inside(call)}
        return [blocker for node, blocker in found.items() if node not in inner]

    def _find_blockers(self, function: str) -> dict[libcst.CSTNode, Blocker]:
        found: dict[libcst.CSTNode, Blocker] = {}
        for site, place in self._calls.get(function, ()):
            target = self.blocking.target(site)
            if target is None and (how := self.how_given(site.node, site.scope)) not in {None, THREAD, EXIT, LISTEN}:
                target = self.given(site)
                if place.how == "call":  # and not in what another call gets
                    place = replace(place, how=how or "")  # noqa: PLW2901
            if target is not None:
                found[site.node] = Blocker(function, site, target, place)
        for site, place in self._entered.get(function, ()):
            if (target := self.blocking.entered(site)) is not None:
                found[site.node] = Blocker(function, site, target, place)
        return found

    # -- where it starts ---------------------------------------------------------------------------------------

    def _find_starts(self) -> frozenset[str]:
        kept = {name for name, reason in self._facts.kept.items() if reason == KEEP_SYNC}
        return frozenset(self.coroutines - kept - self.tests - self.apart)

    @cached_property
    def apart(self) -> set[str]:
        """
        The functions that only tasks of Celery and scripts lead to: their event loop has nothing else to run.

        A script is what a ``__main__`` block calls, what ``pyproject.toml`` names, a command of ``typer`` or ``click``,
        and what code that stays sync gives to ``asyncio.run`` or to a runner. One that starts several coroutines, or a
        server, has something else to run; and nothing tells what runs a function that it gives away.
        """
        facts, roots, tests = self._facts, self._facts.roots, self._facts.test_modules
        called = {name: {*others} for name, others in facts.called.items()}
        for name, steps in self.steps.items():
            called.setdefault(name, set()).update(step.callee for step in steps)
        started = self._started()
        for caller, callee in started:
            called.get(caller, set()).discard(callee)
        scripts = {*find_commands(facts), *entry_points(facts), *(callee for _, callee in started)} - self.tests
        given = set()
        for ref in self._graph.references:
            if (ref.holder, ref.function) in started or gets_command(ref, self._symbols) is not None:
                continue
            if self._is_given(ref, LISTEN):  # it runs with the session, in the same event loop
                called.setdefault(ref.holder, set()).add(ref.function)
            else:
                given.add((ref.holder, ref.function))
        found = _closure(scripts, called)
        for holder, function in given:
            called.setdefault(holder, set()).add(function)
        others = {function for holder, function in given if holder in found}
        found |= _closure(facts.tasks, called)
        registered = {
            name for name, reasons in roots.async_reasons.items() if set(reasons) - {ALREADY_ASYNC, TEST, FIXTURE}
        }
        others |= {name for name in called if name not in found and self._module_of(name) not in tests}
        others |= found.intersection(site.caller for site in self._code.calls if self._starts_several(site))
        return found - _closure(others | ((registered | facts.forced) & found), called)

    def _started(self) -> set[tuple[str, str]]:
        """Return the functions that scripts start, each with the code that does, but for what tests start."""
        facts, symbols, found = self._facts, self._symbols, set()
        for edge in self._graph.edges:
            if edge.module not in facts.test_modules:
                is_in_block = edge.caller == edge.module and is_in_main(
                    CallSite(edge.module, *astuple(edge.span)), symbols
                )
                if is_in_block or self._starts_loop(edge.caller, facts.uses.run_by.get(edge.node)):
                    found.add((edge.caller, edge.callee))
        for ref in self._graph.references:
            if ref.module not in facts.test_modules and ref.receiver is not None:
                runner = symbols.resolve(ref.receiver.func, symbols.scope_named(ref.holder, ref.module, ref.span))
                if self._starts_loop(ref.holder, runner):
                    found.add((ref.holder, ref.function))
        return found

    def _starts_loop(self, caller: str, runner: str | None) -> bool:
        """Tell whether code that stays sync gives a coroutine to what starts an event loop for it."""
        return runner in STARTERS and caller not in self.coroutines

    def _starts_several(self, site: Site[libcst.Call]) -> bool:
        func = site.node.func
        is_method = isinstance(func, libcst.Attribute) and func.attr.value in AT_ONCE_METHODS
        return is_method or self._symbols.resolve(func, site.scope) in AT_ONCE

    def _module_of(self, name: str) -> str:
        """Return the module of a function or class, or the module that a name is one of."""
        info = self._symbols.functions.get(name) or self._symbols.classes.get(name)
        return name if info is None else info.module


def calls_inside(node: libcst.CSTNode) -> Iterator[libcst.CSTNode]:
    """Yield the calls that make the object whose method a call runs."""
    current: libcst.CSTNode = node.func if isinstance(node, libcst.Call) else node
    while isinstance(current, libcst.Attribute | libcst.Subscript | libcst.Call):
        if isinstance(current, libcst.Call):
            yield current
        current = current.func if isinstance(current, libcst.Call) else current.value
