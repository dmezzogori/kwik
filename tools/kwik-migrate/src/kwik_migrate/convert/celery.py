"""
The split of the tasks of Celery: a coroutine with the body of the task, and the task, which runs it with the runner.

``task_shapes`` says which statements of a task the transaction of the runner replaces. What the core rewrites have
made of the others moves to the coroutine, in the order they had. The task keeps its decorators, signature and
docstring, so what sends it does not change.
"""

from __future__ import annotations

import re
from dataclasses import astuple
from typing import TYPE_CHECKING, cast

import libcst
import libcst.matchers as m
from libcst.metadata import PositionProvider

from kwik_migrate.convert import findings, names
from kwik_migrate.convert.circles import closes_circle
from kwik_migrate.convert.codes import entry
from kwik_migrate.convert.roots import SERVED
from kwik_migrate.convert.runner_starts import given_to_anyio, served, starts_in, with_runner
from kwik_migrate.convert.scopes import Scope
from kwik_migrate.convert.tasks import ANOTHER_DATABASE, runs_in_place
from kwik_migrate.convert.transform import Hook

if TYPE_CHECKING:
    from collections.abc import Collection, Iterator, Mapping, Sequence

    from kwik_migrate.convert.analysis import Analysis
    from kwik_migrate.convert.calls import CallEdge
    from kwik_migrate.convert.config import Config
    from kwik_migrate.convert.symbols import FunctionInfo, SymbolIndex
    from kwik_migrate.convert.task_shapes import Plain
    from kwik_migrate.convert.transform import ModuleContext
    from kwik_migrate.index import ModuleInfo
    from kwik_migrate.report import Entry

BLANK_LINES = 2
"""Between two functions at the top of a module, when the source does not show how many there are."""
PRAGMA = re.compile(r"#\s*(noqa|type:|pragma|nosec)")
"""A comment that is for a tool and about its own line."""
NO_SPACE = libcst.SimpleWhitespace("")

IS_EAGER = m.Name(m.MatchIfTrue(lambda name: name.lower() in names.ALWAYS_EAGER))
SAYS_EAGER = m.SimpleString(m.MatchIfTrue(lambda text: text.strip("'\"").lower() in names.ALWAYS_EAGER))
EAGER_TARGET = (
    IS_EAGER | m.Attribute(attr=IS_EAGER) | m.Subscript(slice=[m.SubscriptElement(slice=m.Index(value=SAYS_EAGER))])
)
MAKES_EAGER = (
    m.Assign(targets=[m.ZeroOrMore(), m.AssignTarget(target=EAGER_TARGET), m.ZeroOrMore()])
    | m.AnnAssign(target=EAGER_TARGET)
    | m.Arg(keyword=IS_EAGER)
    | m.DictElement(key=SAYS_EAGER)
)
"""What gives a value to the option that makes tasks run where they are sent."""
IMPORTS = m.SimpleStatementLine([m.Import() | m.ImportFrom()])
RUNS_BODY = m.SimpleStatementLine([m.Return(m.Call(args=[m.Arg(m.Name() | m.Attribute(), star=""), m.ZeroOrMore()]))])
"""The statements of a task that was split before, besides its docstring: it may have to import the runner itself."""

CALLED = "`{}` is a task whose runner starts an event loop, and it is called where one runs already, in {}"
SEND = "send it with `.delay(...)`, or await what it does with the session of the caller"
RUN_BY = "`{}` starts an event loop with its runner, and it is called where one runs already, in {}"
RUN_THERE = "`{}` starts an event loop with its runner, and it runs where one runs already"
TAKE_SESSION = (
    "await there what {} does, in an `async def` function that takes the session of the caller: the `transaction` of a "
    "runner works only in what the runner runs"
)
WAITED_FOR = "`{}`, the `runner` of `[tool.kwik-migrate]`, does not show {}, and {} not split until it does"
UNREADABLE = "where its settings come from"
DIFFERENT = "that it has the settings that the tasks give to `create_engine`"
READABLE = (
    "make it with `AsyncRunner(make_settings)`, for the function or class whose result the tasks give to"
    " `create_engine`, or with `AsyncRunner(lambda: settings)` for a variable of a module; when the call has arguments,"
    " put it into a function that both use; then convert again"
)
EAGER = (
    "`task_always_eager` makes a task run where it is sent, and one whose runner starts an event loop fails there when"
    " async code or another such task sends it"
)
NOT_EAGER = (
    "leave it out, and in a test call the task from a function that is not async, or await the `async def` with its"
    " body; the fixture `task_runner` gives either the connection of the test"
)


def split_tasks(analysis: Analysis) -> dict[str, str]:
    """Return the tasks that are split, each with the coroutine function that has its body, by their full names."""
    symbols = analysis.facts.symbols
    return {
        name: f"{symbols.functions[name].module}.{task.shape.body}"
        for name, task in analysis.tasks.items()
        if task.shape is not None
    }


def bodies_of_tasks(analysis: Analysis) -> dict[str, str]:
    """Return the tasks that are split, now or before, each with the coroutine function that has its body."""
    functions = analysis.facts.symbols.functions
    before = {
        name: _body_run_by(functions[name], analysis.facts.symbols)
        for name, task in analysis.tasks.items()
        if task.shape is None
    }
    return split_tasks(analysis) | {name: body for name, body in before.items() if body is not None}


def _body_run_by(task: FunctionInfo, symbols: SymbolIndex) -> str | None:
    """Return the coroutine function that a task runs with its own arguments, when it does nothing else."""
    block = task.node.body
    statements = block.body if isinstance(block, libcst.IndentedBlock) else [libcst.SimpleStatementLine(block.body)]
    *others, last = statements[int(task.node.get_docstring() is not None) :] or [None]
    if not all(m.matches(one, IMPORTS) for one in others) or not m.matches(last, RUNS_BODY):
        return None
    call = cast("libcst.Call", cast("libcst.Return", cast("libcst.SimpleStatementLine", last).body[0]).value)
    body, *given = call.args
    name = symbols.resolve(body.value, task.scope) or ""
    is_run = symbols.resolve(call.func, task.scope) == f"{names.ASYNC_RUNNER}.run"
    is_body = is_run and name in symbols.functions and symbols.functions[name].is_async
    own = [libcst.Module([]).code_for_node(arg.with_changes(comma=libcst.MaybeSentinel.DEFAULT)) for arg in given]
    return name if is_body and [one.strip() for one in own] == [*_passed(task.node.params)] else None


class CeleryTasks(Hook):
    """Splits the tasks that have a supported shape."""

    def __init__(self, context: ModuleContext) -> None:
        """Find the tasks of the module, and how it can import the runner."""
        super().__init__(context)
        symbols, tasks = context.symbols, context.analysis.tasks
        self._shapes = {
            name: task.shape
            for name, task in tasks.items()
            if task.shape is not None and symbols.functions[name].module == context.module.name
        }
        self._scopes = {shape.scope: shape for shape in self._shapes.values()}
        self._dropped = {site for shape in self._shapes.values() for site in shape.dropped}
        self._runner = context.analysis.facts.runner if self._shapes else None
        self._is_circular = self._runner is not None and closes_circle(
            context.module.name, self._runner.module, symbols.index.modules
        )
        self._gone: set[libcst.CSTNode] = set()
        """The statements to leave out, as they are in the block around them."""
        self._emptied: set[libcst.CSTNode] = set()
        """The blocks that have nothing left."""
        self._opened: dict[libcst.CSTNode, tuple[Sequence[libcst.BaseStatement], Sequence[libcst.EmptyLine]]] = {}
        """The ``try`` statements without a ``finally`` now: what takes the place of each, and the comments after it."""
        self._imports: dict[Plain, list[libcst.BaseStatement]] = {}
        """The import of the runner that a body has to have, found where the body needs it."""

    def _name_of_runner(self, scope: Scope) -> tuple[str, list[libcst.BaseStatement]]:
        """Return the name of the runner in a task, with the import when the task has to have its own."""
        imports, runner = self.context.imports, self._runner
        assert runner is not None  # noqa: S101 - without one, no task is split
        name, statement = imports.name_inside(runner.target, scope)
        if statement is None:
            return name, []
        if not self._is_circular:
            return imports.name_for(runner.name, scope), []
        name, statement = imports.name_inside(runner.name, scope)
        return name, [] if statement is None else [statement]

    # -- the transaction ---------------------------------------------------------------------------------------

    def leave_WithItem(self, original: libcst.WithItem, updated: libcst.WithItem) -> libcst.WithItem:
        """Enter the transaction of the runner in the place of the scope."""
        shape = self._scopes.get(self.context.at(original.item)) if self._scopes else None
        if shape is None:
            return updated
        call = cast("libcst.Call", updated.item)
        commit = next((arg for arg in call.args if arg.keyword is not None and arg.keyword.value == "commit"), None)
        if commit is None:  # which means True for the runner
            equal = libcst.AssignEqual(NO_SPACE, NO_SPACE)
            commit = libcst.Arg(libcst.Name("False"), keyword=libcst.Name("commit"), equal=equal)
        commit = commit.with_changes(comma=libcst.MaybeSentinel.DEFAULT, whitespace_after_arg=NO_SPACE)
        name, self._imports[shape] = self._name_of_runner(self.context.scope)
        func = libcst.Attribute(libcst.Name(name), libcst.Name("transaction"))
        asname = updated.asname
        if asname is None and shape.session is not None:
            asname = libcst.AsName(libcst.Name(shape.session))
        item = call.with_changes(func=func, args=[commit], whitespace_before_args=NO_SPACE)
        return updated.with_changes(item=item, asname=asname)

    def leave_With(self, original: libcst.With, updated: libcst.With) -> libcst.With:
        """Put the comments in the call of the scope above the statement."""
        scopes = [item.item for item in original.items if self._scopes and self.context.at(item.item) in self._scopes]
        lines = [line for scope in scopes for line in _comments_in(scope)]
        return updated.with_changes(leading_lines=[*updated.leading_lines, *lines]) if lines else updated

    # -- what the transaction does itself ----------------------------------------------------------------------

    def leave_SimpleStatementLine(
        self, original: libcst.SimpleStatementLine, updated: libcst.SimpleStatementLine
    ) -> libcst.SimpleStatementLine:
        """Mark a statement that has no use left, for the block around it."""
        if self._dropped and self.context.at(original) in self._dropped:
            self._gone.add(updated)
            self.context.awaits_inserted -= len(m.findall(updated, m.Await()))
        return updated

    def leave_SimpleStatementSuite(
        self, original: libcst.SimpleStatementSuite, updated: libcst.SimpleStatementSuite
    ) -> libcst.SimpleStatementSuite:
        """Mark a ``finally`` that is on one line with the only statement in it."""
        if self._dropped and self.context.at(original.body[0]) in self._dropped:
            self._emptied.add(updated)
            self.context.awaits_inserted -= len(m.findall(updated, m.Await()))
        return updated

    def leave_IndentedBlock(
        self,
        original: libcst.IndentedBlock,  # noqa: ARG002
        updated: libcst.IndentedBlock,
    ) -> libcst.IndentedBlock:
        """Leave out what is marked, and put its comments above what comes next."""
        if not any(statement in self._gone or statement in self._opened for statement in updated.body):
            return updated
        body: list[libcst.BaseStatement] = []
        lines: list[libcst.EmptyLine] = []
        for statement in updated.body:
            if statement in self._gone:
                lines += [*statement.leading_lines, *_comments_in(statement.with_changes(leading_lines=[]))]
                continue
            kept, after = self._opened.get(statement, ([statement], []))
            for one in kept:
                body.append(_below(lines, one))
                lines = []
            lines = [*after]
        while lines and lines[-1].comment is None:
            lines.pop()
        block = updated.with_changes(body=body, footer=[*lines, *updated.footer])
        if not body:
            self._emptied.add(block)
        return block

    def leave_Try(self, original: libcst.Try, updated: libcst.Try) -> libcst.Try:  # noqa: ARG002
        """Leave out a ``finally`` with nothing left in it, and the ``try`` when it has no other use."""
        final = updated.finalbody
        if final is None or final.body not in self._emptied:
            return updated
        after = [*final.leading_lines, *_comments_in(final.with_changes(leading_lines=[]))]
        if updated.handlers:
            rest = updated.with_changes(finalbody=None)
            self._opened[rest] = [rest], after
            return rest
        block = cast("libcst.IndentedBlock", updated.body)
        first, *others = block.body
        lines = [*updated.leading_lines, *_comments_in(block.header)]
        self._opened[updated] = [_below(lines, first), *others], [*block.footer, *after]
        return updated

    # -- the task ----------------------------------------------------------------------------------------------

    def leave_FunctionDef(
        self, original: libcst.FunctionDef, updated: libcst.FunctionDef
    ) -> libcst.FunctionDef | libcst.FlattenSentinel[libcst.BaseStatement]:
        """Move the body of a task to a coroutine function, which the task runs."""
        info = cast("FunctionInfo", self.context.symbols.owners[original])
        shape = self._shapes.get(info.name)
        if shape is None:
            return updated
        self.context.functions_converted += 1
        block = cast("libcst.IndentedBlock", updated.body)
        first = cast("libcst.SimpleStatementLine", original.body.body[0])
        has_docstring = original.get_docstring() is not None and len(first.body) == 1
        docstring, statements = block.body[:has_docstring], block.body[has_docstring:]
        above, below = _apart(updated.leading_lines)
        blank = [line for line in above if line.comment is None][-BLANK_LINES:]
        statement = self._imports[shape]
        header = updated.with_changes(
            leading_lines=above,
            decorators=[],
            lines_after_decorators=[],
            asynchronous=libcst.Asynchronous(),
            name=libcst.Name(shape.body),
            body=libcst.IndentedBlock([]),
        ).deep_clone()
        inner = [*statement, _spaced(statements[0], 1 if statement else 0), *statements[1:]]
        body = header.with_changes(body=block.with_changes(header=libcst.TrailingWhitespace(), body=inner))
        # What the task imports itself has moved, so only its parameters can hide a name of the module.
        own = {param.name: info.scope.bindings[param.name] for param in info.parameters}
        scope = Scope("function", info.module, info.name, info.scope.parent, own)
        name, statement = self._name_of_runner(scope)
        run = libcst.parse_statement(f"return {name}.run({', '.join([shape.body, *_passed(updated.params)])})")
        task = updated.with_changes(
            leading_lines=[*(blank or [libcst.EmptyLine(indent=False)] * BLANK_LINES), *below],
            body=block.with_changes(body=[*docstring, *statement, _spaced(run, 1 if statement else 0)], footer=[]),
        )
        return libcst.FlattenSentinel([body, task])


def _comments_in(node: libcst.CSTNode) -> list[libcst.EmptyLine]:
    """Return the comments in some code, each on a line of its own, without those that were for its lines alone."""
    comments = cast("Sequence[libcst.Comment]", m.findall(node, m.Comment()))
    return [libcst.EmptyLine(comment=comment) for comment in comments if not PRAGMA.match(comment.value)]


def _below[Statement: libcst.BaseStatement](lines: Sequence[libcst.EmptyLine], statement: Statement) -> Statement:
    """Return a statement with more lines above it, but no second blank line after a blank one."""
    if not lines:
        return statement
    found: list[libcst.EmptyLine] = []
    for line in (*lines, *statement.leading_lines):
        if line.comment is not None or not found or found[-1].comment is not None:
            found.append(line)
    return statement.with_changes(leading_lines=found)


def _spaced[Statement: libcst.BaseStatement](statement: Statement, count: int) -> Statement:
    """Return a statement with ``count`` blank lines above it and its comments."""
    lines = [*statement.leading_lines]
    while lines and lines[0].comment is None:
        lines.pop(0)
    return statement.with_changes(leading_lines=[*[libcst.EmptyLine(indent=False)] * count, *lines])


def _apart(lines: Sequence[libcst.EmptyLine]) -> tuple[list[libcst.EmptyLine], list[libcst.EmptyLine]]:
    """Divide the lines above a function after the last blank one: only the comments below it are about the function."""
    place = next((place for place in range(len(lines), 0, -1) if lines[place - 1].comment is None), 0)
    return [*lines[:place]], [*lines[place:]]


def _passed(params: libcst.Parameters) -> Iterator[str]:
    """Yield the arguments that give a function what one with the same parameters got."""
    yield from (param.name.value for param in (*params.posonly_params, *params.params))
    if isinstance(params.star_arg, libcst.Param):
        yield f"*{params.star_arg.name.value}"
    yield from (f"{param.name.value}={param.name.value}" for param in params.kwonly_params)
    if params.star_kwarg is not None:
        yield f"**{params.star_kwarg.name.value}"


# -- what is reported ------------------------------------------------------------------------------------------


def report(analysis: Analysis, config: Config) -> list[Entry]:  # noqa: ARG001
    """
    Return the entries of the tasks: one for each that is left as it is and reaches a coroutine, or one for them all.

    The second is for a runner that cannot be read, or that has other settings than all of them. A task that starts an
    event loop has one for the async code that calls it, and all of these have one for the setting that makes them run
    where they are sent; also in a project that has been converted. So has any other function that starts one with a
    runner: for the async code that calls it, or itself where nothing does and it is served. A test that calls one of
    them is left to the rules for tests.
    """
    tasks, runner = analysis.tasks, analysis.facts.runner
    modules = analysis.facts.symbols.index.modules
    found = []
    for name, task in tasks.items():
        if (problem := task.problem) is not None:
            path, message = modules[problem.site.module].path, f"`{name}` {problem.reason}"
            found.append(entry(problem.code, path, problem.site.line, message, problem.fix))
    waiting = sum(task.state == "reported" and task.problem is None for task in tasks.values())
    if waiting and runner is not None:
        count = "1 task is" if waiting == 1 else f"{waiting} tasks are"
        what, fix = (DIFFERENT, f"{READABLE}; {ANOTHER_DATABASE}") if runner.settings else (UNREADABLE, READABLE)
        message = WAITED_FOR.format(runner.name, what, count)
        found.append(entry("CV043", modules[runner.site.module].path, runner.site.line, message, fix))
    starting = {name for name, task in tasks.items() if task.starts_loop}
    if starting:
        found += _made_eager(modules)
    there = _started_in_loops(analysis)
    others = {name: run for name, run in with_runner(analysis).items() if name not in tasks | there}
    return sorted([*found, *there.values(), *_called_from_loops(analysis, starting, others)])


def _called_from_loops(analysis: Analysis, tasks: Collection[str], others: Mapping[str, str]) -> Iterator[Entry]:
    """
    Yield an entry for each task that async code calls, at the first place, with all the others.

    The ``others`` are functions that start a runner as well, each with what it runs.
    """
    facts, starting = analysis.facts, {*tasks, *others}
    if not starting:
        return
    symbols, reach = facts.symbols, analysis.reach
    in_loop, in_served = analysis.in_event_loop | analysis.in_async_code, served(analysis) if others else ()
    calls: dict[str, list[CallEdge]] = {}
    for edge in given_to_anyio(analysis):
        if edge.callee in starting:
            calls.setdefault(edge.callee, []).append(edge)
    for edge in runs_in_place(symbols, facts.graph, facts.references, starting):
        running = in_served if edge.callee in others else in_loop
        is_there = edge.caller in running and edge.module not in facts.test_modules
        if edge.callee in starting and is_there and not reach.is_apart(edge, is_open=edge.callee in tasks):
            calls.setdefault(edge.callee, []).append(edge)
    for name, found in calls.items():
        edges = sorted(found, key=lambda edge: (edge.module, astuple(edge.span)))
        lines: dict[str, dict[str, None]] = {}
        for edge in edges:
            lines.setdefault(edge.caller, {})[str(edge.span.line)] = None
        callers = findings.listed([f"`{caller}` ({_lines(at)})" for caller, at in lines.items()])
        path, line = symbols.index.modules[edges[0].module].path, edges[0].span.line
        text, fix = (RUN_BY, _with_session(others[name])) if name in others else (CALLED, SEND)
        yield entry("CV042", path, line, text.format(name, callers), fix)


def _started_in_loops(analysis: Analysis) -> dict[str, Entry]:
    """Return an entry for each function that starts a runner itself where a loop runs, at the first call."""
    found: dict[str, Entry] = {}
    facts = analysis.facts
    there = {name for name, reasons in facts.roots.async_reasons.items() if not SERVED.isdisjoint(reasons)}
    there |= facts.asynchronous | analysis.to_async
    for site, run in starts_in(facts.graph.code.calls, analysis):
        name, module = site.caller, facts.symbols.index.modules[site.module]
        if name in there and name not in found and module.name not in facts.test_modules:
            line = facts.symbols.span_of(site.module, site.node).line
            found[name] = entry("CV042", module.path, line, RUN_THERE.format(name), _with_session(run))
    return found


def _with_session(run: str) -> str:
    return TAKE_SESSION.format(f"`{run.rpartition('.')[2]}`" if run else "the function that it runs")


def _lines(numbers: Collection[str]) -> str:
    return f"{'lines' if len(numbers) > 1 else 'line'} {findings.listed([*numbers])}"


def _made_eager(modules: Mapping[str, ModuleInfo]) -> Iterator[Entry]:
    """Yield an entry for each place that makes tasks run where they are sent."""
    for module in modules.values():
        if names.EAGER not in module.code.lower():
            continue
        positions = module.wrapper.resolve(PositionProvider)
        for node in m.findall(module.wrapper.module, MAKES_EAGER):
            value = getattr(node, "value", None)
            if value is not None and not m.matches(value, m.Name("False")):
                yield entry("CV042", module.path, positions[node].start.line, EAGER, NOT_EAGER)
