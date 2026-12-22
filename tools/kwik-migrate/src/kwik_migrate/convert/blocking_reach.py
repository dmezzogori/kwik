"""
What the event loop of an application runs, and how it gets there: the way from an ``async def`` to a blocking call.

It is a graph of functions, made from the calls of the project (``graph``) with these differences:

- what a thread runs is left out, and so is what nothing is known to run: a lambda counts only where what gets it is
  known to call it. What runs at the exit of the process is left out too;
- a method of an object that no type shows is followed by where the object was made (``BlockingCalls.classes``);
- a function under a decorator of the project runs where the wrapper runs it, maybe in a thread. When it is not known
  what a decorator does, a call that is awaited does not run the function: a plain one gives nothing to await;
- the getter and the setter of a property are apart, the second with ``SETTER`` after its name;
- a lambda that handles an event has a name of its own.

Every step has its ``Place``, which says what can be given to a thread instead.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Literal

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.calls import MANAGERS
from kwik_migrate.convert.inference import PROPERTIES, is_accessor
from kwik_migrate.convert.resolve import is_transparent, run_sync_callback
from kwik_migrate.convert.roots import ALREADY_ASYNC, FIXTURE, KEEP_SYNC, TEST
from kwik_migrate.convert.scopes import LOCALS, Assigned, Received
from kwik_migrate.convert.symbols import FunctionInfo

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence

    from kwik_migrate.convert.analysis import Analysis
    from kwik_migrate.convert.blocking import BlockingCalls
    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.sites import Site

How = Literal[
    *("call", "implicit", "wrapper", "override"),
    *("called", "finishes", "lazy", "kept", "callback", "signal", "run_sync", "generator"),
]
"""
How something is run.

``call``: by a call of it. ``implicit``: without one, as a property. ``wrapper``: by a decorator. ``override``: by the
method it takes the place of. The others are for a function, lambda or generator expression that is given to a call:
``finishes`` when it has run once that call is over, ``lazy`` when it runs as the result is read, ``kept`` when an
object keeps it, ``callback`` when the event loop calls it later, ``signal`` when a signal does, ``run_sync`` with the
sync session. A lambda in a variable is ``called``, and nothing says what reads a ``generator`` expression.
"""

FINISH = frozenset(
    {
        *(f"builtins.{name}" for name in ("max", "min", "sorted")),
        *(f"json.{name}" for name in ("dump", "dumps", "load", "loads")),
        *("functools.reduce", "re.sub", "re.subn"),
    }
)
FINISH_METHODS = frozenset({"sort"})
LAZY = ("builtins.filter", "builtins.iter", "builtins.map", "itertools.")
CALLBACKS = frozenset({"add_done_callback", "call_at", "call_later", "call_soon", "call_soon_threadsafe"})
SIGNAL = "signal.signal"
AT_EXIT = frozenset({"atexit.register", "weakref.finalize"})

THREAD, EXIT, LISTEN = "thread", "exit", "listen"
"""What a call does with a function when that is no step: another thread runs it, nothing in the loop, or an event."""
CHOICE = ("called", "finishes", "lazy", "kept", "callback", "signal", "run_sync", LISTEN, THREAD, EXIT)
"""Of several calls that get the same lambda, the first of these counts."""

KNOWN_DECORATORS = names.CACHES | names.COROUTINE_DECORATORS | PROPERTIES | {names.CONTEXT_MANAGER}
"""The decorators of libraries that run the function where they are called."""

SETTER = ".setter"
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

    how: How
    module: str = ""
    node: libcst.CSTNode | None = None
    call: libcst.Call | None = None
    within: tuple[libcst.BaseExpression, ...] = ()


@dataclass(frozen=True, eq=False)
class Step:
    """A function that another one runs."""

    callee: str
    place: Place


@dataclass(frozen=True, eq=False)
class Blocker:
    """A call that blocks, or a ``with`` that does, in ``function``; ``target`` is the name of what it runs."""

    function: str
    site: Site[libcst.BaseExpression]
    target: str
    place: Place


def plain(function: str) -> str:
    """Return the name a function has in the tables of the project."""
    return function.removesuffix(SETTER)


def chains_from(
    starts: Iterable[str], steps: Mapping[str, Sequence[Step]], without: Collection[str]
) -> dict[str, Chain]:
    """Return the functions that ``starts`` lead to, each with its shortest chain, the first by name of several."""
    found: dict[str, Chain] = {name: (name,) for name in starts if name not in without}
    level = dict(found)
    while level:
        following: dict[str, Chain] = {}
        for chain in level.values():
            for step in steps.get(chain[-1], ()):
                if step.callee not in found and plain(step.callee) not in without:
                    longer = (*chain, step.callee)
                    following[step.callee] = min(longer, following.get(step.callee, longer))
        found |= following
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


def _is_setter(info: FunctionInfo) -> bool:
    return is_accessor(info.node) and any(
        isinstance(item.decorator, libcst.Attribute) and item.decorator.attr.value == SETTER[1:]
        for item in info.node.decorators
    )


class Reach:
    """The code of the application, function by function, with what each runs in its own thread."""

    def __init__(self, analysis: Analysis, blocking: BlockingCalls) -> None:
        """Read the calls of the project of ``analysis``."""
        self._facts = facts = analysis.facts
        self._symbols = symbols = facts.symbols
        self._graph = facts.graph
        self._code = code = facts.graph.code
        self._blocking = blocking
        self.coroutines = analysis.to_async | {info.name for info in symbols.function_of.values() if info.is_async}
        """The functions that are ``async def`` after the conversion, in one of their definitions at least."""
        self._mixed = self.coroutines - analysis.to_async - facts.asynchronous
        """Those of them that another definition has as a plain one."""
        self.tests = frozenset(name for name in symbols.functions if facts.is_test_code(name))
        self._given = self._find_given()
        """What each lambda, generator expression and call that is an argument is given to, and what that does."""
        self.lambdas = {self._name_of(node): site for node, (how, site) in self._given.items() if how == LISTEN}
        """The lambdas that handle an event, by the names they have here, with the call of ``listen``."""
        self._stored = {target for target, _ in code.stored}
        self._setters = {info.name for info in symbols.function_of.values() if _is_setter(info)}
        self._in_setters = {
            site.node
            for site in (*code.calls, *code.reads, *code.entered)
            if isinstance(site.owner, FunctionInfo) and site.owner.name in self._setters and _is_setter(site.owner)
        }
        self.steps: dict[str, list[Step]] = {}
        """What each function runs, without what a thread does."""
        self._add_edges()
        self._add_references()
        self._add_objects()
        self._runs: dict[str, str | None] = {}
        self._elsewhere: set[str] = set()
        """The functions that a decorator runs in a thread."""
        self._read_decorators()
        self.callers: dict[str, list[str]] = {}
        for caller, steps in self.steps.items():
            for step in steps:
                self.callers.setdefault(step.callee, []).append(caller)
        self._entered = self._by_function(code.entered)
        self._calls = self._by_function(code.calls)
        self._blockers: dict[str, list[Blocker]] = {}
        self._targets: dict[str, dict[libcst.CSTNode, str]] = {}
        self.starts = self._find_starts()
        """The ``async def`` functions that the event loop runs, whoever calls them."""

    # -- where code runs ---------------------------------------------------------------------------------------

    def _find_given(self) -> dict[libcst.CSTNode, tuple[str, Site[libcst.Call]]]:
        found: dict[libcst.CSTNode, tuple[str, Site[libcst.Call]]] = {}
        for site in self._code.calls:
            for node, how in self._gets(site):
                if node not in found or CHOICE.index(how) < CHOICE.index(found[node][0]):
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

    def how_given(self, call: libcst.Call, scope: Scope) -> str | None:
        """Return what a call does with a function that it is given, None when that is not known."""
        name = self._symbols.resolve(call.func, scope) or ""
        method = call.func.attr.value if isinstance(call.func, libcst.Attribute) else ""
        is_reader = any(self._symbols.is_subclass(name, reader) for reader in names.READ_IN_THREAD)
        is_of_package = name.startswith(names.SYNC_CONSUMER_PACKAGES) and method != names.RUN_SYNC
        rules = {
            THREAD: is_reader or name in names.THREADS or method in names.THREAD_METHODS,
            LISTEN: name == names.EVENT_LISTEN,
            EXIT: name in AT_EXIT,
            "signal": name == SIGNAL,
            "callback": method in CALLBACKS,
            "finishes": name in FINISH or method in FINISH_METHODS,
            "lazy": name.startswith(LAZY),
            "kept": name in names.SYNC_CONSUMERS or is_of_package,
        }
        return next((how for how, applies in rules.items() if applies), None)

    def _reads_all(self, call: libcst.Call, scope: Scope) -> bool:
        """Tell whether a call reads a generator expression to its end before it returns."""
        is_join = isinstance(call.func, libcst.Attribute) and call.func.attr.value == "join"
        return is_join or self._symbols.resolve(call.func, scope) in names.GENERATOR_CONSUMERS

    def _name_of(self, node: libcst.CSTNode) -> str:
        """Return a name for a lambda that handles an event, which no function has."""
        site = self._given[node][1]
        span = self._symbols.span_of(site.module, node)
        return f"{site.caller}.<lambda:{span.line}:{span.column}>"

    def _locate(  # noqa: PLR0913
        self,
        node: libcst.CSTNode,
        caller: str,
        module: str,
        within: tuple[libcst.BaseExpression, ...],
        *,
        how: str,
        call: libcst.Call | None,
    ) -> tuple[str, Place] | None:
        """
        Return the function that runs a place, and what it is there; None for what the event loop may not run.

        In a lambda or generator expression, it is what the call does that gets the outermost one.
        """
        function, found = f"{caller}{SETTER}" if node in self._in_setters else caller, None
        for outer in within:
            kind, receiver = self._given.get(outer, (None, None))
            if kind in {THREAD, EXIT} or (kind is None and isinstance(outer, libcst.Lambda)):
                return None
            if kind == LISTEN:
                function = self._name_of(outer)
            elif isinstance(outer, libcst.Lambda | libcst.GeneratorExp) and found is None:
                found = kind or "generator", None if receiver is None else receiver.node
        how, call = found or (how, call)
        return function, Place(how, module, node, call, within)  # type: ignore[arg-type]

    # -- the steps ---------------------------------------------------------------------------------------------

    def _add(self, located: tuple[str, Place] | None, callee: str | None) -> None:
        is_known = callee is not None and plain(callee) in self._symbols.functions and plain(callee) not in self.tests
        if located is not None and callee is not None and is_known:
            self.steps.setdefault(located[0], []).append(Step(callee, located[1]))

    def _is_read_elsewhere(self, node: libcst.CSTNode, callee: str) -> bool:
        """Tell whether a call only makes a generator, for a thread to read."""
        is_given = self._given.get(node, ("", None))[0] == THREAD
        return is_given and self._symbols.functions[callee].is_generator

    def _add_edges(self) -> None:
        for edge in self._graph.edges:
            if edge.module in self._facts.test_modules or edge.kind == "thread":
                continue
            callee, how = edge.callee, edge.kind if edge.kind in {"implicit", "run_sync"} else "call"
            if edge.node in self._stored:
                callee = f"{callee}{SETTER}" if callee in self._setters else None
            elif self._is_read_elsewhere(edge.node, callee):
                continue
            call = edge.node if isinstance(edge.node, libcst.Call) else None
            self._add(self._locate(edge.node, edge.caller, edge.module, edge.within, how=how, call=call), callee)

    def _add_references(self) -> None:
        """Add the functions that are given to what calls them."""
        for ref in self._graph.references:
            if ref.module in self._facts.test_modules or ref.receiver is None:
                continue
            how = self.how_given(ref.receiver, self._symbols.scope_named(ref.holder, ref.module))
            if how not in {None, THREAD, EXIT, LISTEN}:
                located = self._locate(ref.node, ref.holder, ref.module, ref.within, how=how or "", call=ref.receiver)
                self._add(located, ref.function)

    def _add_objects(self) -> None:
        """Add the methods of the objects that no type shows."""
        for site in self._code.calls:
            if isinstance(func := site.node.func, libcst.Attribute):
                for method in self._methods(site, func.value, (func.attr.value,)):
                    if not self._is_read_elsewhere(site.node, method):
                        self._add(self._locate_site(site, "call", site.node), method)
        for site in self._code.entered:
            for method in self._methods(site, site.node, MANAGERS):
                self._add(self._locate_site(site, "implicit", None), method)
        for site in self._code.reads:
            for method in self._methods(site, site.node.value, (site.node.attr.value,)):
                is_property = not PROPERTIES.isdisjoint(self._symbols.functions[method].decorators)
                if is_property and site.node not in self._stored:
                    self._add(self._locate_site(site, "implicit", None), method)

    def _methods(
        self, site: Site[libcst.BaseExpression], node: libcst.BaseExpression, wanted: Sequence[str]
    ) -> list[str]:
        """Return the methods of the project that an object without a type may have by some names."""
        if site.is_quoted or site.module in self._facts.test_modules or self._blocking.is_typed(node, site.scope):
            return []
        classes = self._blocking.classes(node, site.scope)
        found = (self._symbols.find_method(cls, name) for cls in classes for name in wanted)
        return [method for method in found if method is not None and method in self._symbols.functions]

    def _locate_site(
        self, site: Site[libcst.BaseExpression], how: str, call: libcst.Call | None
    ) -> tuple[str, Place] | None:
        return self._locate(site.node, site.caller, site.module, site.within, how=how, call=call)

    # -- decorators --------------------------------------------------------------------------------------------

    def _read_decorators(self) -> None:
        """Take out what a decorator runs in a thread, or may not run at all, and add wrappers and overrides."""
        hidden = set()
        for name, info in self._symbols.functions.items():
            if name in self.tests or name in self.coroutines or not info.decorators:
                continue
            where = self._where_run(name, info)
            if where == THREAD:
                self._elsewhere.add(name)
            elif where is None:
                hidden.add(name)
        awaited = {site.node for site in self._code.calls if self._blocking.gives_coroutine(site)}
        self.steps = {
            name: [step for step in steps if step.callee not in hidden or step.place.node not in awaited]
            for name, steps in self.steps.items()
            if name not in self._elsewhere
        }
        for name in self._symbols.functions.keys() - self.tests:
            others = [(other, "override") for other in self._graph.overrides.get(name, ())]
            others += [(other, "wrapper") for other in self._wrappers_of(name)]
            for other, how in others:
                if other not in self.tests:
                    self.steps.setdefault(name, []).append(Step(other, Place(how)))  # type: ignore[arg-type]

    def _wrappers_of(self, name: str) -> list[str]:
        """Return what decorators put in the place of a function, without what is for the other kind of function."""
        found = self._graph.wrappers.get(name, ())
        is_async = bool(found) and name in self.coroutines
        idle = self._facts.uses.decorators.of(self._symbols.functions[name]).idle if is_async else ()
        return [wrapper for wrapper in found if wrapper not in idle]

    def _where_run(self, name: str, info: FunctionInfo) -> str | None:
        """Return ``THREAD`` when a decorator runs a function in one, and None when it is not known what it does."""
        wrappers = [self._runs_function(wrapper) for wrapper in self._graph.wrappers.get(name, ())]
        if THREAD in wrappers or not names.THREADS.isdisjoint(info.decorators):
            return THREAD
        is_known = all(
            is_transparent(decorator, self._symbols)
            or decorator in KNOWN_DECORATORS
            or decorator in self._symbols.functions
            for decorator in info.decorators
        )
        return "" if is_known and None not in wrappers else None

    def _runs_function(self, wrapper: str) -> str | None:
        """Return where a wrapper runs what it is around: ``THREAD``, None when that is not known, or an empty text."""
        if wrapper not in self._runs:
            self._runs[wrapper] = self._read_wrapper(wrapper)
        return self._runs[wrapper]

    def _read_wrapper(self, wrapper: str) -> str | None:
        decorator = self._symbols.raw_functions[self._symbols.functions[wrapper].scope].enclosing
        inside = f"{decorator.name}.{LOCALS}."
        own = {name: [s.callee for s in steps if s.callee.startswith(inside)] for name, steps in self.steps.items()}
        reached = _closure([wrapper], own)
        is_elsewhere = False
        for site in self._code.calls:
            if not site.caller.startswith(inside):
                continue
            if self._is_parameter(site.node.func, site.scope, decorator):
                located = self._locate_site(site, "call", site.node)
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
            call = site.node if isinstance(site.node, libcst.Call) else None
            if (located := self._locate_site(site, "call", call)) is not None:
                found.setdefault(located[0], []).append((site, located[1]))
        return found

    def _is_other_definition(self, site: Site[libcst.BaseExpression]) -> bool:
        """Tell whether code is in the plain one of several definitions of a function, when another is async."""
        return isinstance(site.owner, FunctionInfo) and site.owner.name in self._mixed and not site.owner.is_async

    def blockers(self, function: str) -> list[Blocker]:
        """Return what blocks in the code of a function."""
        if function not in self._blockers:
            self._blockers[function] = [] if function in self._elsewhere else self._find_blockers(function)
        return self._blockers[function]

    def _find_blockers(self, function: str) -> list[Blocker]:
        found: dict[libcst.CSTNode, Blocker] = {}
        for site, place in self._calls.get(function, ()):
            target = self._blocking.target(site)
            if target is None:
                how = self.how_given(site.node, site.scope)
                target = None if how in {None, THREAD, EXIT, LISTEN} else self._blocking.given(site)
                if place.how == "call":  # and not in what another call gets
                    place = replace(place, how=how)  # noqa: PLW2901
            if target is not None:
                found[site.node] = Blocker(function, site, target, place)
        for site, place in self._entered.get(function, ()):
            if (target := self._blocking.entered(site)) is not None:
                found[site.node] = Blocker(function, site, target, place)
        self._targets[function] = {node: blocker.target for node, blocker in found.items()}
        inner = {node for blocker in found.values() for node in calls_inside(blocker.site.node)}
        return [blocker for node, blocker in found.items() if node not in inner]

    @property
    def functions(self) -> Collection[str]:
        """The functions with calls or ``with`` statements."""
        return self._calls.keys() | self._entered.keys()

    def targets(self, function: str) -> dict[libcst.CSTNode, str]:
        """Return all the calls that block in a function, with what they call, also those that make a client."""
        self.blockers(function)
        return self._targets.get(function, {})

    # -- where it starts ---------------------------------------------------------------------------------------

    def _find_starts(self) -> frozenset[str]:
        kept = {name for name, reason in self._facts.kept.items() if reason == KEEP_SYNC}
        return frozenset(self.coroutines - kept - self.tests - self._of_tasks())

    def _of_tasks(self) -> set[str]:
        """Return the functions that only tasks of Celery lead to: the loop of a worker has nothing else to run."""
        facts, roots = self._facts, self._facts.roots
        called = {name: {*others} for name, others in facts.called.items()}
        for name, steps in self.steps.items():
            called.setdefault(name, set()).update(plain(step.callee) for step in steps)
        for ref in self._graph.references:
            called.setdefault(ref.holder, set()).add(ref.function)
        found = _closure(facts.tasks, called)
        registered = {
            name for name, reasons in roots.async_reasons.items() if set(reasons) - {ALREADY_ASYNC, TEST, FIXTURE}
        }
        started = {entry_point.replace(":", ".") for entry_point in facts.config.entry_points}
        others = {name for name in called if name not in found and self._module_of(name) not in facts.test_modules}
        return found - _closure(others | ((registered | started | facts.forced) & found), called)

    def _module_of(self, name: str) -> str:
        """Return the module of a function or class, or the module that a name is one of."""
        info = self._symbols.functions.get(plain(name)) or self._symbols.classes.get(name)
        return name if info is None else info.module


def calls_inside(node: libcst.CSTNode) -> Iterator[libcst.CSTNode]:
    """Yield the calls that make the object whose method a call runs."""
    current: libcst.CSTNode = node.func if isinstance(node, libcst.Call) else node
    while isinstance(current, libcst.Attribute | libcst.Subscript | libcst.Call):
        if isinstance(current, libcst.Call):
            yield current
        current = current.func if isinstance(current, libcst.Call) else current.value
