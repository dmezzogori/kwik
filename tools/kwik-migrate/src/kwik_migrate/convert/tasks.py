"""
The tasks of Celery: each is split into an async body and a sync wrapper, or reported, or needs nothing.

A worker calls a task without awaiting it, so the function that has the decorator never becomes a coroutine. The body
of one that is split runs in the event loop that the runner starts for it, with an engine of its own. So it can neither
call what starts another loop, as any other task does once it is split, nor share an engine with code that runs in
other loops.
"""

from __future__ import annotations

from dataclasses import astuple, dataclass
from typing import TYPE_CHECKING, Literal

import libcst
import libcst.matchers as m

from kwik_migrate.convert import names
from kwik_migrate.convert.calls import CallEdge
from kwik_migrate.convert.contexts import CALLBACK, consumer_of, is_run_in_thread
from kwik_migrate.convert.inference import argument
from kwik_migrate.convert.references import RIGHT
from kwik_migrate.convert.runners import settings_of, values_behind
from kwik_migrate.convert.scopes import LOCALS
from kwik_migrate.convert.task_shapes import BY_HAND, Plain, Problem, read_task, site_of, starts_loop
from kwik_migrate.convert.uses import CallSite

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence

    from kwik_migrate.convert.calls import CallGraph
    from kwik_migrate.convert.fixpoint import Facts
    from kwik_migrate.convert.references import References
    from kwik_migrate.convert.runners import Runner
    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.symbols import FunctionInfo, SymbolIndex

TaskState = Literal["split", "reported", "untouched"]

SIGNATURE = m.Call(func=m.Attribute(attr=m.Name(m.MatchIfTrue(names.SIGNATURES.__contains__))))

THROUGH = "is not split: it calls `{}`, which {}"
STARTS_LOOP = "starts an event loop, and that fails where one runs already"
IS_TASK = "is a task that starts an event loop as well, and that fails where one runs already"
SHARES = "uses `{}`, an engine or session factory that code in other event loops uses as well"
SHARED = f"is not split: it {SHARES}"
CALL_BY_HAND = f"send a task with `.delay(...)`, or await what it does; then convert again, or {BY_HAND}"
SHARE_BY_HAND = f"pass it the session of the task, and so its transaction; then convert again, or {BY_HAND}"
USE_OWN = f"use the session of the task in its place, and so its transaction; then convert again, or {BY_HAND}"
NO_RUNNER = "is not split: `runner` in `[tool.kwik-migrate]` {}"
NOT_SET = "is not set"
NOT_FOUND = "is `{}`, which is not a variable of a module of the project, written as `module:name`"
CONFIGURE = "make an `AsyncRunner` in a module of the application, name it there, and convert again"
OTHER_SETTINGS = "is not split: nothing shows that its engine has the settings of the runner `{}`"
ANOTHER_DATABASE = f"for another database, make a runner with its settings, and with that one {BY_HAND}"
SAME_SETTINGS = (
    "for the same database, give both the same function, or the same variable of a module, as in"
    " `create_engine(make_settings())` and `AsyncRunner(make_settings)`, or `create_engine(settings)` and"
    f" `AsyncRunner(lambda: settings)`, and convert again; {ANOTHER_DATABASE}"
)


@dataclass(frozen=True)
class Task:
    """
    A task of Celery.

    ``split``: it reaches a coroutine and has a supported ``shape``. ``reported``: it reaches one and is left as it is,
    because of ``problem``, or of the runner when it has none. ``untouched``: it reaches none.
    """

    function: str
    state: TaskState
    shape: Plain | None = None
    problem: Problem | None = None
    starts_loop: bool = True
    """Whether it starts an event loop, once it is split or already."""


def find_tasks(symbols: SymbolIndex, graph: CallGraph) -> dict[str, FunctionInfo]:
    """Return the functions of the project that are tasks of Celery, by their decorator."""
    found = {
        info.name: info
        for site, info in graph.code.decorators
        if not info.is_async and is_task(site.node, site.scope, symbols)
    }
    return {name: found[name] for name in sorted(found)}


@dataclass(frozen=True, eq=False)
class Surroundings:
    """What a task has to be seen with, besides its own source."""

    symbols: SymbolIndex
    graph: CallGraph
    references: References
    reaching: Collection[str]
    """The functions that reach a coroutine."""
    kept: Collection[str]
    """The functions that stay sync, with a sync engine."""
    setting: str | None
    """The ``runner`` setting."""
    runner: Runner | None
    """The runner that it names."""
    shared_by: Callable[[FunctionInfo], Iterable[tuple[CallSite, str]]]
    """Gives the places in a function that name an async engine or session factory of a module or class."""
    left: Mapping[str, Problem]
    """The tasks that are not split because of what an analysis with them split has shown."""
    without_loop: Collection[str]
    """The functions that start an event loop, and of which an analysis has shown that ``await`` takes its place."""
    followed: Collection[libcst.CSTNode] = frozenset()
    """The calls of the function that a ``Depends`` has, which do not name it."""


def classify_tasks(tasks: dict[str, FunctionInfo], around: Surroundings) -> dict[str, Task]:
    """Classify the tasks of a project."""
    symbols, found, plain = around.symbols, {}, {}
    edges: dict[str, list[CallEdge]] = {}
    for edge in runs_in_place(symbols, around.graph, around.references, tasks) if tasks else ():
        edges.setdefault(edge.caller, []).append(edge)
    loops, runners, called = set(), set(), set()
    for site in around.graph.code.calls if tasks else ():
        name = symbols.resolve(site.node.func, site.scope)
        if starts_loop(site.node, name) and site.caller not in around.without_loop:
            loops.add(site.caller)
        elif name in names.RUNNER_CALLS:
            runners.add(site.caller)
            called.add(symbols.resolve(site.node.func.value, site.scope))
    reaching = {name for name in tasks if name in around.reaching or name in loops}
    starting = dict.fromkeys(loops | runners, STARTS_LOOP) | dict.fromkeys(reaching, IS_TASK)
    for name, info in tasks.items():
        if name not in reaching:
            found[name] = Task(name, "untouched", starts_loop=name in runners)
            continue
        shape = read_task(info, symbols, around.followed)
        problem = shape if isinstance(shape, Problem) else around.left.get(name)
        problem = problem or _obstacle(info, around, edges, starting)
        if isinstance(shape, Plain) and problem is None:
            plain[name] = shape
        else:
            found[name] = Task(name, "reported", problem=problem)
    return found | {task.function: task for task in _beside_runner(plain, around, called)}


def loops_to_take_out(facts: Facts, replaced: Collection[CallSite]) -> frozenset[str]:
    """
    Return the functions that keep a task from being split with an event loop, when ``await`` takes the place of that.

    ``replaced`` has the calls that start one and get an ``await`` instead. Without them the next run would split the
    task, so this one does.
    """
    reasons = {task.problem.reason for task in facts.tasks.values() if task.problem is not None}
    places: dict[str, list[CallSite]] = {}
    for site in facts.graph.code.calls if reasons else ():
        if starts_loop(site.node, facts.symbols.resolve(site.node.func, site.scope)):
            places.setdefault(site.caller, []).append(site_of(site.node, site.module, facts.symbols))
    return frozenset(
        name
        for name, sites in places.items()
        if THROUGH.format(name, STARTS_LOOP) in reasons and all(site in replaced for site in sites)
    )


def runs_in_place(
    symbols: SymbolIndex, graph: CallGraph, references: References, tasks: Collection[str]
) -> Iterator[CallEdge]:
    """
    Yield the places where a function runs another one in its own thread, one that starts another not included.

    Besides the calls, these are the functions that are given to what calls them, as in ``map(load, books)``, or to a
    function of the project that may call them; the calls of those that a table or an object has; those that make the
    defaults of a new object; and the tasks that are run without a worker: with ``task.apply()``, or by a signature that
    is called or applied. What gets a task may well send it, so there it has to be certain that it is called.
    """
    yield from (edge for edge in graph.edges if edge.kind != "thread")
    for reference in graph.references:
        name, holder, module = reference.function, reference.holder, reference.module
        given = references.given_to(reference)
        is_run = given is not None and (
            given.handling == "called" or (given.handling not in RIGHT and name not in tasks)
        )
        if (is_run or consumer_of(reference, symbols) == CALLBACK) and not is_run_in_thread(reference, symbols):
            yield CallEdge(holder, name, module, reference.span, "unproven", reference.node, reference.within)
        for site in references.tables.calls_of(reference.node):
            span = symbols.span_of(site.module, site.node)
            yield CallEdge(site.caller, name, site.module, span, "unproven", site.node, site.within)
    in_lambdas: dict[libcst.BaseExpression, list[str]] = {}
    for edge in graph.edges:
        for node in edge.within:
            in_lambdas.setdefault(node, []).append(edge.callee)
    for site in graph.code.calls:
        found = [name for name in _run_by(site.node.func, site.scope, symbols) if name in tasks]
        for factory, scope in default_factories(site.node, site.scope, symbols):
            found += in_lambdas.get(factory, ())
            found += [info.name for info in symbols.functions_behind(factory, scope)]
        for name in found:
            span = symbols.span_of(site.module, site.node)
            yield CallEdge(site.caller, name, site.module, span, "call", site.node, site.within)


def default_factories(
    call: libcst.Call, scope: Scope, symbols: SymbolIndex
) -> Iterator[tuple[libcst.BaseExpression, Scope]]:
    """
    Yield what makes the defaults of an object that ``call`` makes: ``new`` of ``field(default_factory=new)``.

    Each comes with the scope that evaluates it. A field that the call gives a value needs none, and a default may be an
    object that has some itself.
    """
    pending, seen = [(call, scope)], set()
    while pending:
        call, scope = pending.pop()
        cls = symbols.resolve(call.func, scope) or ""
        fields = () if cls in seen else symbols.declared_fields(cls)
        seen.add(cls)
        named = _keywords_of(call)
        count = sum(arg.keyword is None and not arg.star for arg in call.args)
        for place, name in enumerate(fields):
            binding, _ = symbols.attribute_bindings(cls, name)[0]
            value = getattr(binding, "value", None)
            factory = argument(value, None, "default_factory") if isinstance(value, libcst.Call) else None
            if factory is None or name in named:
                continue
            if place >= count or not _keywords_of(value).isdisjoint({"init", "kw_only"}):
                yield factory, binding.scope
                inner = m.findall(factory, m.Call()) if isinstance(factory, libcst.Lambda) else [libcst.Call(factory)]
                pending += [(one, binding.scope) for one in inner]


def _keywords_of(call: libcst.Call) -> set[str]:
    return {arg.keyword.value for arg in call.args if arg.keyword is not None}


def _run_by(func: libcst.BaseExpression, scope: Scope, symbols: SymbolIndex) -> Iterator[str | None]:
    """Yield the names of what a call of ``func`` runs in its place, when it is a method or a signature of a task."""
    is_method = isinstance(func, libcst.Attribute) and func.attr.value in names.EAGER_CALLS
    if is_method:
        yield symbols.resolve(func.value, scope)
        if func.attr.value != names.APPLY:
            return
    # ``task.s(1)()``, ``chain(task.s(1), other.s()).apply()``, or the same with a variable.
    node = func.value if is_method else func
    for value, inside in [(node, scope), *values_behind(node, scope, symbols)]:
        for call in m.findall(value, SIGNATURE) if is_method else [value]:
            if m.matches(call, SIGNATURE):
                yield symbols.resolve(call.func.value, inside)


def _obstacle(
    task: FunctionInfo, around: Surroundings, edges: Mapping[str, Sequence[CallEdge]], starting: Mapping[str, str]
) -> Problem | None:
    """
    Return why the body of a task cannot run in an event loop of its own: it, or what it calls, needs another one.

    ``edges`` has the calls of each function in its own thread, and ``starting`` the functions that start an event
    loop, with the reason. What may take the place of a function that is called counts like the function: an override,
    and the wrapper of a decorator.
    """
    functions = around.symbols.functions
    own = [task.name, *(name for name in functions if name.startswith(f"{task.name}.{LOCALS}."))]
    for name in own:
        for site, variable in around.shared_by(functions[name]):
            return Problem("CV042", site, SHARED.format(variable), USE_OWN)
    seen: set[str] = set()
    level = [(edge.callee, edge) for name in own for edge in edges.get(name, ())]
    while level:
        following = []
        for name, first in level:
            if name in seen:
                continue
            seen.add(name)
            reason, fix = starting.get(name), CALL_BY_HAND
            if reason is None and name not in around.kept:
                variable = next((variable for _, variable in around.shared_by(functions[name])), None)
                reason, fix = None if variable is None else SHARES.format(variable), SHARE_BY_HAND
                following += [(edge.callee, first) for edge in edges.get(name, ())]
                others = (*around.graph.overrides.get(name, ()), *around.graph.wrappers.get(name, ()))
                following += [(other, first) for other in others]
            if reason is not None:
                return Problem("CV042", CallSite(first.module, *astuple(first.span)), THROUGH.format(name, reason), fix)
        level = following
    return None


def _beside_runner(shapes: Mapping[str, Plain], around: Surroundings, called: Collection[str | None]) -> Iterator[Task]:
    """
    Yield the tasks that only the runner can keep from being split: it has to have the settings of their engines.

    Those without a problem of their own wait for a change of the runner: it cannot be read, or has other settings than
    all of them, and these are the same. One that is ``called`` already, as after a first conversion, is not changed.
    """
    runner, functions = around.runner, around.symbols.functions
    given = {name: settings_of(shape.settings, functions[name].scope, around.symbols) for name, shape in shapes.items()}
    known = [settings for settings in given.values() if settings]
    agree = bool(known) and (runner is None or runner.target not in called) and bool(frozenset.intersection(*known))
    for name, settings in given.items():
        problem, site = None, site_of(functions[name].node, functions[name].module, around.symbols)
        if runner is None:
            why = NOT_FOUND.format(around.setting) if around.setting else NOT_SET
            problem = Problem("CV043", site, NO_RUNNER.format(why), CONFIGURE)
        elif not runner.settings.isdisjoint(settings):
            yield Task(name, "split", shapes[name])
            continue
        elif runner.settings and not (agree and settings):
            problem = Problem("CV042", site, OTHER_SETTINGS.format(runner.name), SAME_SETTINGS)
        yield Task(name, "reported", problem=problem)


def is_task(decorator: libcst.BaseExpression, scope: Scope, symbols: SymbolIndex) -> bool:
    """Tell whether a decorator, or what is called with a function in its place, makes a task of Celery."""
    node = decorator.func if isinstance(decorator, libcst.Call) else decorator
    name = symbols.resolve(node, scope) or ""
    if name.startswith(names.CELERY):
        return name.rpartition(".")[2] in {names.TASK, names.SHARED_TASK}
    if not isinstance(node, libcst.Attribute) or node.attr.value != names.TASK or name in symbols.functions:
        return False
    # ``@app.task``: the application is one of Celery, or nothing says what it is.
    app = symbols.type_of(node.value, scope)
    if app is None:
        app = symbols.results_of.get(symbols.resolve(node.value, scope) or "")
    return app is None or app in symbols.functions or app.startswith(names.CELERY) or _derives(app, symbols)


def _derives(cls: str, symbols: SymbolIndex) -> bool:
    return cls in symbols.classes and any(base.startswith(names.CELERY) for base in symbols.order_behind(cls))
