"""
What changes in the tests besides their fixtures: requests of the client, calls of tasks, and mocks.

The analysis awaits the requests of kwik's client, which ``clients`` finds, and the tests around them become async like
those that call any other coroutine. The rest is done here:

- a fixture ``client`` that only makes one by hand gives way to that of kwik, and annotations name ``KwikClient``;
- a task that is split is called through its body, since its runner refuses to start in the event loop of a test, and
  the test requests ``task_runner``, which puts the body on its connection; where no loop runs it stays as it is, and
  where one does and nothing can await, it is reported (``with_task_calls``);
- a plain mock that takes the place of a coroutine becomes an ``AsyncMock`` (``patches``);
- ``assert_max_queries(session=...)`` becomes ``assert_max_queries(target=...)``.

What else does not work with an async client or session is reported: see also ``client_uses``, and ``held_reads`` and
``doubles`` for what is reported once for all modules.
"""

from __future__ import annotations

from dataclasses import astuple, replace
from typing import TYPE_CHECKING, cast

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.advice import AWAIT_ELSEWHERE, FIXES
from kwik_migrate.convert.analysis import analyse
from kwik_migrate.convert.celery import bodies_of_tasks, split_tasks
from kwik_migrate.convert.client_uses import ClientUses
from kwik_migrate.convert.clients import FUNCTION, Finding, scope_of
from kwik_migrate.convert.findings import BIND_SESSIONS, PLACES
from kwik_migrate.convert.inference import argument
from kwik_migrate.convert.patches import (
    ASYNC_MOCK,
    GIVEN_TO_SYNC,
    PLAIN_MOCKS,
    given_by_override,
    is_session_dependency,
    listed,
    overrides_in,
    reported_calls,
)
from kwik_migrate.convert.runner_starts import for_tests, starts_in
from kwik_migrate.convert.scopes import GET_FIXTURE, LOCALS, Assigned
from kwik_migrate.convert.symbols import ClassInfo, FunctionInfo
from kwik_migrate.convert.task_shapes import site_of
from kwik_migrate.convert.tests_graph import FixtureGraph
from kwik_migrate.convert.transform import Hook
from kwik_migrate.convert.type_names import type_names
from kwik_migrate.convert.uses import CallSite, code_of

if TYPE_CHECKING:
    from collections.abc import Container, Iterable, Iterator, Mapping, Sequence

    from kwik_migrate.convert.analysis import Analysis
    from kwik_migrate.convert.roots import Roots, Unfollowed
    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.sites import Code, Site
    from kwik_migrate.convert.symbols import SymbolIndex
    from kwik_migrate.convert.transform import ModuleContext

RUN, APPLY = "run", "apply"
"""The methods of a task that run it in their place: the first is the same as calling it."""

IN_LOOP = (
    "`getfixturevalue` runs in the event loop of the test here, and cannot set up {}: that has to be awaited. pytest "
    "keeps the error of a session fixture: every later test that uses it fails in its setup with `Runner.run() cannot "
    "be called from a running event loop`"
)
REQUEST_IT = (
    "request it by a parameter, or with `@pytest.mark.usefixtures(...)`: `getfixturevalue` gives what is set up already"
)
OWN_SESSION = "`_get_session` is overridden here, which gives an `AsyncSession` in 2.0"
REMOVE_IT = (
    "remove it: `client` puts the sessions of the application on the connection of the test; for another application, "
    f"send the requests inside {BIND_SESSIONS}"
)
MOCK_IT = (
    "give it an async mock, to go on seeing what the application does with its session: an `async def` override that "
    "yields a `MagicMock(spec=AsyncSession)`, of `sqlalchemy.ext.asyncio`, and take it out again before the test ends: "
    "`client` refuses an override that is left"
)
RESPONSE = "`{}` annotates a response of kwik's client, which is an `{}` in 2.0"
RENAME = "name `{}`"
RUNS_TASK = "`{}` starts an event loop with its runner, and is run here where one runs already"
STARTS_LOOP = "`{}` starts an event loop here, where one runs already"
AWAIT_BODY = "`await {}(...)` in its place, in a test with the fixture `task_runner`"
AWAIT_RUN = "await what the runner runs in its place, in a test with the fixture `task_runner`"
AWAIT_LEADING = (
    "make `{}` an `async def` function, with {} in the place of what starts the runner, and await it here, in a test "
    "with the fixture `task_runner`"
)
WITHOUT_RUNNER = "`{}` leads to {}, which needs the fixture `task_runner` outside a worker"
FOR_EACH_TEST = "make it a fixture for each test, without a wider `scope`, and request `task_runner` in it"


def without_settled_overrides(roots: Roots, graph: FixtureGraph, symbols: SymbolIndex) -> Roots:
    """
    Return the roots without the registrations in tests that are not followed and need not be.

    For what takes the place of ``_get_session``, the finding that is made here says to remove it, whatever it runs. For
    a mock that seeds the database, that of ``doubles`` says what to give.
    """
    settled, open_ = set[CallSite](), set[CallSite]()
    """The places that put such items in the dictionary, and those that put in others which are not followed."""
    for module, code in graph.clients.code.items():
        for site, dependency, value in overrides_in(code, symbols):
            place, scope = site_of(site.anchor, module, symbols), site.scope
            if is_session_dependency(dependency, scope, symbols):
                settled.add(place)
            elif not isinstance(value, libcst.Lambda) and given_by_override(value, scope, symbols) is None:
                open_.add(place)
        for site in code.calls:
            seed = argument(site.node, None, "seed_db")
            things = [] if seed is None else graph.things(seed, site.scope)
            if things and all(one.kind == "made" and one.name in PLAIN_MOCKS for one in things):
                settled.add(site_of(site.anchor, module, symbols))

    def is_settled(one: Unfollowed) -> bool:
        return CallSite(one.module, *astuple(one.span)) in settled - open_

    return replace(roots, unfollowed=tuple(one for one in roots.unfollowed if not is_settled(one)))


# -- tasks -----------------------------------------------------------------------------------------------------


def with_task_calls(analysis: Analysis) -> Analysis:
    """
    Return the analysis with the calls in tests that run a task which is split: they await its body.

    Which tasks are split is known only once the project is analysed, so it is analysed again when tests call one. A
    call that nothing can await stays, since the runner starts there as before, unless a loop runs there in the end. One
    in a lambda, a property or the like stays in any case, and so does that of a task that was split before: where a
    loop runs, these are reported.
    """
    facts, bodies = analysis.facts, bodies_of_tasks(analysis)
    graph = facts.fixtures
    if not bodies or not isinstance(graph, FixtureGraph):
        return analysis
    sites, split = [site for code in graph.clients.code.values() for site in code.calls], split_tasks(analysis)
    called = {site: task for site in sites if (task := _task_called(site, analysis, RUN)) in split}
    called = {site: task for site, task in called.items() if _why_not_there(site, analysis) is None}
    left = {site for site in called if _has_no_loop(site, analysis)}
    running, tests = _in_loop(analysis), _tests_behind({site.caller for site in called.keys() - left}, analysis)
    calls = {
        site: task
        for site, task in called.items()
        if site not in left or site.caller in running or tests & _tests_behind({site.caller}, analysis)
    }
    while True:
        bodies_called = {site: bodies[task] for site, task in calls.items()}
        with_runner = _needing_runner(sites, bodies_called, bodies.values(), analysis)
        if not with_runner and not calls:
            return analysis
        given = replace(
            graph,
            calls={**graph.calls, **{site.node: body for site, body in bodies_called.items()}},
            # The task is what the source calls there, and has the code that the body gets.
            unproven={**graph.unproven, **{site.node: (task,) for site, task in calls.items()}},
            task_calls={site.node: body for site, body in bodies_called.items()},
            with_runner=with_runner,
        )
        found = analyse(facts.symbols, facts.roots, facts.config, facts.manifest, given)
        split = split_tasks(found)
        if split.keys() >= set(calls.values()):
            return found
        # A test that is left because of these calls may be all that converted what such a task passes on.
        calls = {site: task for site, task in calls.items() if task in split}


def _needing_runner(
    sites: Iterable[Site[libcst.Call]],
    called: Mapping[Site[libcst.Call], str],
    bodies: Container[str],
    analysis: Analysis,
) -> dict[str, tuple[str, ...]]:
    """
    Return the tests and fixtures that lead to the bodies of tasks, each with these: those ``called`` now, by the call.

    A body that the source awaits already comes from an earlier run. That one has made the tests request the fixture,
    and only what lives longer than a test cannot.
    """
    symbols, kept, found = analysis.facts.symbols, analysis.facts.kept, dict[str, set[str]]()
    for site in sites:
        body = called.get(site) or symbols.resolve(site.node.func, site.scope) or ""
        # ``unittest`` does not fill the parameters of its tests.
        for one in _tests_behind({site.caller}, analysis) - kept.keys() if body in bodies else ():
            if site in called or _outlives_a_test(one, symbols):
                found.setdefault(one, set()).add(body)
    return {name: tuple(sorted(leading)) for name, leading in found.items()}


def _in_loop(analysis: Analysis) -> frozenset[str]:
    """Return the functions that run in an event loop, whether they are ``async def`` or something async calls them."""
    return analysis.to_async | analysis.facts.asynchronous | analysis.in_async_code


def _has_no_loop(site: Site[libcst.Call], analysis: Analysis) -> bool:
    """
    Tell whether nothing awaits a call, and no event loop runs there unless something else needs one.

    That is so in a test that ``unittest`` runs, and in a fixture that lives longer than a test.
    """
    if site.caller in analysis.facts.kept or site.caller in analysis.pinned:
        return True
    kept, behind = analysis.facts.kept, _tests_behind({site.caller}, analysis)
    return bool(behind) and all(one in kept or _outlives_a_test(one, analysis.facts.symbols) for one in behind)


def _why_not_there(site: Site[libcst.Call], analysis: Analysis) -> str | None:
    """Return why a call is in a place that cannot await: a lambda, a generator expression, or a special function."""
    for one in reversed(site.within):
        if isinstance(one, libcst.Lambda | libcst.GeneratorExp):
            return PLACES["lambda" if isinstance(one, libcst.Lambda) else "generator"]
    return analysis.sync_only.get(site.caller)


def _outlives_a_test(function: str, symbols: SymbolIndex) -> bool:
    """Tell whether a function is a fixture that lives longer than a test, and cannot request what does not."""
    return any(
        scope_of(one) != FUNCTION
        for one in symbols.project_fixtures()
        if one.function is not None and one.function.name == function
    )


def _task_called(site: Site[libcst.Call], analysis: Analysis, method: str) -> str | None:
    """Return the task that ``task.<method>(...)`` runs in its place, or ``task(...)``, which is the method ``run``."""
    func, symbols = site.node.func, analysis.facts.symbols
    candidates = [func.value] if isinstance(func, libcst.Attribute) and func.attr.value == method else []
    candidates += [func] if method == RUN else []
    return next((name for one in candidates if (name := symbols.resolve(one, site.scope)) in analysis.tasks), None)


def _started(site: Site[libcst.Call], analysis: Analysis, starting: Container[str]) -> str | None:
    """Return the task, or other function that starts a runner, among those of ``starting`` that a call runs."""
    task = _task_called(site, analysis, RUN)
    name = task or analysis.facts.symbols.resolve(site.node.func, site.scope)
    if name not in starting:
        return None
    is_open = task is not None or site.node in analysis.patches.in_loop
    return None if analysis.reach.is_apart(site, is_open=is_open) else name


def _tests_behind(functions: Iterable[str], analysis: Analysis) -> set[str]:
    """Return the tests, the fixtures and the methods for ``unittest`` that lead to some functions, or define them."""
    infos, kept = analysis.facts.symbols.functions, analysis.facts.kept
    callers: dict[str, set[str]] = {}
    for edge in analysis.facts.graph.edges:
        callers.setdefault(edge.callee, set()).add(edge.caller)
    pending, seen, found = [*functions], set(functions), set()
    while pending:
        name = pending.pop()
        if name in kept or (name in infos and infos[name].pytest_role is not None):
            found.add(name)
            continue
        outer = name.rpartition(f".{LOCALS}.")[0]
        following = ({outer} if outer else callers.get(name, set())) - seen
        pending += following
        seen |= following
    return found


# -- the hook --------------------------------------------------------------------------------------------------


class CallsInTests(Hook):
    """The clients, tasks and mocks in the tests, with what is left to do by hand; other modules are not changed."""

    def __init__(self, context: ModuleContext) -> None:
        """Start without an edit."""
        super().__init__(context)
        self._names: dict[libcst.CSTNode, tuple[str, Scope]] = {}
        """The names that are replaced, each with the new one and the scope that evaluates it."""
        self._attributes: set[libcst.CSTNode] = set()
        """The attributes of ``mocker`` that become ``AsyncMock``."""
        self._patches: set[libcst.CSTNode] = set()
        """The calls of ``patch`` that have to be told what to make."""
        self._made_by_hand: Container[str] = ()
        """The functions of the fixtures in the place of ``client``, which have a finding themselves."""
        self._left = context.analysis.facts.in_left_test
        """The tests that are left as they are because of sync code, with the functions in them."""
        graph = context.analysis.facts.fixtures
        self._code: Code | None = None
        if isinstance(graph, FixtureGraph) and context.module.name in graph.clients.code:
            self._graph = graph.after(context.analysis)
            self._code = graph.clients.code[context.module.name]

    def visit_Module(self, node: libcst.Module) -> None:  # noqa: ARG002
        """Read the mocks, and report what does not work and stays."""
        if self._code is None:
            return
        analysis = self.context.analysis
        module, patches = self.context.module.name, analysis.patches
        for mock, scope in patches.plain_mocks.items():
            if patches.is_of_mocker(mock, scope):
                self._attributes.add(mock)
            else:
                self._names[mock] = (ASYNC_MOCK, scope)
        self._patches = patches.without_callable
        uses, own = ClientUses(analysis, self._graph), analysis.own_apps
        self._made_by_hand = uses.made_by_hand
        found = [*patches.findings.get(module, ()), *uses.read(module, self._code), *self._run_in_loop(self._code)]
        found += [
            Finding("CV055", site.node, OWN_SESSION, MOCK_IT if own.gives_mock(value, site.scope) else REMOVE_IT)
            for site, dependency, value in overrides_in(self._code, self.context.symbols)
            if is_session_dependency(dependency, site.scope, self.context.symbols)
            if site.caller not in self._made_by_hand
            if site.node in own.left_in_client or not own.is_right(value, site.scope)
        ]
        found += [
            Finding("CV055", site.node, GIVEN_TO_SYNC.format(name), own.fix_of(name))
            for site, name in own.given_to_sync.values()
            if site.module == module and site.caller not in self._left
        ]
        for finding in found:
            self.context.report(*finding)

    # -- what is reported --------------------------------------------------------------------------------------

    def _run_in_loop(self, code: Code) -> Iterator[Finding]:
        """Yield the calls that fail where an event loop runs: they set up an async fixture, or start a runner."""
        analysis = self.context.analysis
        starting, leading = for_tests(analysis)
        bodies = starting | bodies_of_tasks(analysis)
        running, reported = _in_loop(analysis), reported_calls(analysis)
        in_loop = [site for site in code.calls if site.caller in running or site.node in analysis.patches.in_loop]
        for site, run in starts_in(in_loop, analysis):
            yield from self._of_task(site, STARTS_LOOP.format(code_of(site.node.func)), run)
        for site in in_loop:
            func = site.node.func
            if analysis.listeners.replaced.has(site):
                continue
            if (task := _started(site, analysis, bodies)) is not None and site.node not in self._graph.task_calls:
                yield from self._of_task(site, RUNS_TASK.format(task), bodies[task], task if task in leading else "")
            elif not isinstance(func, libcst.Attribute):
                continue
            elif func.attr.value == GET_FIXTURE:
                # What the fixture gives may have a finding there: one that says both when the name is not in sight.
                is_said = self.context.at(site.node) in reported and site.node not in self._graph.named
                if not is_said and (missing := self._missing(site)):
                    yield Finding("CV052", site.node, IN_LOOP.format(listed(missing)), REQUEST_IT)
            elif func.attr.value == APPLY and (task := _task_called(site, analysis, APPLY)) in bodies:
                yield from self._of_task(site, RUNS_TASK.format(task), bodies[task])

    def _of_task(self, site: Site[libcst.Call], message: str, body: str, leading: str = "") -> Iterator[Finding]:
        """
        Yield what to do about a runner that starts where an event loop runs, by a call that stays.

        A function that is only ``leading`` to it is what the test is about, and not the body that the runner runs.
        """
        if self.context.analysis.is_in_left_test(site.caller):
            return
        name = body.rpartition(".")[2]
        fix = AWAIT_BODY.format(name) if body else AWAIT_RUN
        if leading:
            what = f"`await {name}(...)`" if body else "an `await` of what it runs"
            fix = AWAIT_LEADING.format(leading.rpartition(".")[2], what)
        reason = _why_not_there(site, self.context.analysis)
        fix = fix if reason is None else f"{fix}: {FIXES.get(reason, AWAIT_ELSEWHERE)}"
        yield Finding("CV042", site.node, message, fix)

    def _missing(self, site: Site[libcst.Call]) -> list[str]:
        """Return the fixtures for which ``getfixturevalue`` has to await something, in some test that leads there."""
        graph, symbols, found = self._graph, self.context.symbols, dict[str, None]()
        for test in sorted(_tests_behind({site.caller}, self.context.analysis)):
            raw = symbols.raw_functions[symbols.functions[test].scope]
            for name in symbols.names_asked(raw, site.node) or ():
                missing = graph.set_up_for(name, test) - graph.set_up_by(test)
                if any(one.is_async or one.function in graph.clients.removed for one in missing):
                    found[name] = None
        return [*found]

    # -- edits -------------------------------------------------------------------------------------------------

    def visit_FunctionDef(self, node: libcst.FunctionDef) -> None:
        """Note the annotations of a function that name a client or a response of it."""
        if self._code is None:
            return
        symbols = self.context.symbols
        info = cast("FunctionInfo", symbols.owners[node])
        raw, stays = symbols.raw_functions[info.scope], info.name in self._left
        for _, param in raw.parameters:
            if param.annotation is not None:
                values = [(param.name, raw.scope)]
                self._read_annotation(param.annotation.annotation, raw.outer, values, stays=stays)
        if node.returns is not None:
            given = [(value, raw.scope) for value in (raw.yielded if raw.is_generator else raw.returned)]
            self._read_annotation(node.returns.annotation, raw.outer, given, stays=stays)

    def visit_AnnAssign(self, node: libcst.AnnAssign) -> None:
        """Note the annotation of a variable, or of an attribute that the methods of a class set."""
        if self._code is None:
            return
        scope, owner, target = self.context.scope, self.context.owner, node.target
        values = [] if node.value is None else [(node.value, scope)]
        if node.value is None and isinstance(owner, ClassInfo) and isinstance(target, libcst.Name):
            bindings = [binding for binding, _ in self.context.symbols.attribute_bindings(owner.name, target.value)]
            assigned = [binding for binding in bindings if isinstance(binding, Assigned)]
            values = [(binding.value, binding.scope) for binding in assigned if binding.value is not None]
        stays = owner is not None and owner.name in self._left
        self._read_annotation(node.annotation.annotation, scope, values, stays=stays)

    def _read_annotation(
        self,
        annotation: libcst.BaseExpression,
        scope: Scope,
        values: Sequence[tuple[libcst.BaseExpression, Scope]],
        *,
        stays: bool,
    ) -> None:
        """
        Compare an annotation with the values that it is about, each with its scope.

        The annotation of a client ``stays`` in a test that is left as it is.
        """
        clients, symbols = self._graph.clients, self.context.symbols
        for name in type_names(annotation, scope, symbols) if values else ():
            node = symbols.parse(name) if isinstance(name, libcst.SimpleString) else name
            cls = None if node is None else symbols.resolve(node, scope)
            if cls in names.TEST_CLIENTS and not stays and all(clients.is_client(*value) for value in values):
                self._names[name] = (clients.cls, scope)
            elif cls in names.CLIENT_RESPONSES and all(clients.is_response(*value) for value in values):
                message, fix = RESPONSE.format(cls, names.RESPONSE), RENAME.format(names.RESPONSE)
                self.context.report("CV056", name, message, fix)

    def leave_Name(self, original: libcst.Name, updated: libcst.BaseExpression) -> libcst.BaseExpression:
        """Give a name its new one."""
        return self._renamed(original, updated)

    def leave_Attribute(self, original: libcst.Attribute, updated: libcst.BaseExpression) -> libcst.BaseExpression:
        """Give a dotted name its new one."""
        if original in self._attributes and isinstance(updated, libcst.Attribute):
            return updated.with_changes(attr=libcst.Name(ASYNC_MOCK.rpartition(".")[2]))
        return self._renamed(original, updated)

    def _renamed(
        self, original: libcst.Name | libcst.Attribute, updated: libcst.BaseExpression
    ) -> libcst.BaseExpression:
        found = self._names.get(original)
        return updated if found is None else self.context.imports.replace(original, *found)

    def leave_SimpleString(
        self, original: libcst.SimpleString, updated: libcst.BaseExpression
    ) -> libcst.BaseExpression:
        """Give a name in quotes, of an annotation, its new one."""
        found = self._names.get(original)
        parsed = None if found is None else self.context.symbols.parse(original)
        if found is None or parsed is None or not isinstance(updated, libcst.SimpleString):
            return updated
        name = libcst.Module([]).code_for_node(self.context.imports.replace(parsed, *found))
        return updated.with_changes(value=f"{original.prefix}{original.quote}{name}{original.quote}")

    def leave_Call(self, original: libcst.Call, updated: libcst.BaseExpression) -> libcst.BaseExpression:
        """
        Call the body of a task in its place, where the call can be awaited; tell ``patch`` what mock to make.

        The session whose queries are counted is given by the name that its parameter has in 2.0.
        """
        if original in self._patches and isinstance(updated, libcst.Call):
            name = self.context.imports.name_for(ASYNC_MOCK, self.context.scope)
            equal = libcst.AssignEqual(libcst.SimpleWhitespace(""), libcst.SimpleWhitespace(""))
            new = libcst.Arg(libcst.Name(name), keyword=libcst.Name("new_callable"), equal=equal)
            return updated.with_changes(args=_with_one_more(updated.args, new, len(updated.args)))
        symbols, name = self.context.symbols, names.COUNTS_QUERIES
        is_counting = name not in symbols.functions and symbols.resolve(original.func, self.context.scope) == name
        if is_counting and isinstance(updated, libcst.Call):
            return updated.with_changes(args=[_with_target(arg) for arg in updated.args])
        body = None if self._code is None else self._graph.task_calls.get(original)
        if body is None or not isinstance(updated, libcst.Await) or not isinstance(updated.expression, libcst.Call):
            return updated
        func, scope = original.func, self.context.scope
        if symbols.resolve(func, scope) not in self.context.analysis.tasks:
            func = cast("libcst.Attribute", func).value  # of ``task.run``
        call = updated.expression.with_changes(func=self.context.imports.replace(func, body, scope))
        return updated.with_changes(expression=call)

    def leave_FunctionDef(
        self, original: libcst.FunctionDef, updated: libcst.FunctionDef
    ) -> libcst.FunctionDef | libcst.RemovalSentinel:
        """Remove a fixture that makes the client by hand; request ``task_runner``."""
        if self._code is None:
            return updated
        info = cast("FunctionInfo", self.context.symbols.owners[original])
        if info.name in self._graph.clients.removed:
            return libcst.RemoveFromParent()
        if info.name not in self._graph.with_runner or info.name in self._left or self._requests_runner(info.name):
            return updated
        if _outlives_a_test(info.name, self.context.symbols):
            message = WITHOUT_RUNNER.format(info.name, listed(self._graph.with_runner[info.name]))
            self.context.report("CV042", original, message, FOR_EACH_TEST)
            return updated
        return updated.with_changes(params=_with_parameter(updated.params, names.TASK_RUNNER))

    def _requests_runner(self, function: str) -> bool:
        """Tell whether a test or fixture requests ``task_runner`` already, or a fixture that it leads to does."""
        others = [one.function for one in self._graph.set_up_by(function) if one.function is not None]
        return any(names.TASK_RUNNER in self._graph.requests(one) for one in (function, *others))


def _with_parameter(params: libcst.Parameters, name: str) -> libcst.Parameters:
    """Return the parameters of a test with one more fixture, before the first one that has a default."""
    own = [*params.params]
    place = next((place for place, param in enumerate(own) if param.default is not None), len(own))
    is_annotated = any(param.annotation is not None for param in own)
    new = libcst.Param(libcst.Name(name), annotation=libcst.Annotation(libcst.Name("None")) if is_annotated else None)
    return params.with_changes(params=_with_one_more(own, new, place))


def _with_target(arg: libcst.Arg) -> libcst.Arg:
    """Return an argument of ``assert_max_queries``, whose parameter ``session`` is ``target`` in 2.0."""
    is_session = arg.keyword is not None and arg.keyword.value == "session"
    return arg.with_changes(keyword=libcst.Name("target")) if is_session else arg


def _with_one_more[Item: (libcst.Param, libcst.Arg)](items: Sequence[Item], new: Item, place: int) -> list[Item]:
    """Return parameters or arguments with one more, on a line of its own when it is the last and the others are."""
    own = [*items]
    if own and place == len(own):
        *_, last = own
        new = new.with_changes(comma=last.comma)
        own[-1] = last.with_changes(comma=own[-2].comma if len(own) > 1 else libcst.MaybeSentinel.DEFAULT)
    return [*own[:place], new, *own[place:]]
