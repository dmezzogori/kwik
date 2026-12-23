"""
What the wrapper of a decorator does with the function it is around.

Once the function is a coroutine, a wrapper that does not await gets the coroutine and not its result, before any of it
has run. What it catches, times, locks or repeats is over by then, and so is what it does after the call. What it does
before is right as it is, since the caller awaits at once: the order stays.
"""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.arguments import argument, call_in_started_thread, run_elsewhere
from kwik_migrate.convert.loops import KEPT_RUNNER, RUNNER_RUN, started_loop

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence

    from kwik_migrate.convert.scopes import RawFunction, Scope
    from kwik_migrate.convert.symbols import SymbolIndex

HANDLES = "handles what it raises"
FINISHES = "runs `finally` after it"
REPEATS = "repeats it"
HOLDS = "keeps `{}` open around it"
CALLS_INSIDE = "calls it in a function of its own"
RUNS_AFTER = "runs code after it"
READS = "works on what it gives"
RETURNS = "may return something else"
NOT_AWAITED = "does not await it"
IN_A_THREAD = "runs it in a thread"
TO_ASYNC = "asgiref.sync.sync_to_async"


def calls_of(wrapper: RawFunction, function: str) -> tuple[libcst.Call, ...]:
    """Return the calls of ``function``, a name that the wrapper has from the decorator, in the order of the source."""
    code = _Calls(function)
    wrapper.node.body.visit(code)
    return tuple(code.calls)


def calls_function(func: libcst.BaseExpression, function: str) -> bool:
    """
    Tell whether a call of ``func`` calls ``function``.

    ``function.__call__(...)`` and ``partial(...)(...)`` do as well, and so does a ``lambda`` that calls it.
    """
    match func:
        case libcst.Name(value=value):
            return value == function
        case (
            libcst.Attribute(value=inner, attr=libcst.Name(value="__call__"))
            | libcst.Lambda(body=libcst.Call(func=inner))
        ):
            return calls_function(inner, function)
        case libcst.Call(
            func=libcst.Name(value="partial") | libcst.Attribute(attr=libcst.Name(value="partial")),
            args=[libcst.Arg(value=inner, keyword=None, star=""), *_],
        ):
            return calls_function(inner, function)
    return False


def run_by(call: libcst.Call, scope: Scope, symbols: SymbolIndex) -> tuple[libcst.Arg, ...]:
    """
    Return the arguments of a call that are coroutines which it runs, or many of them.

    A method counts by its name, as in ``group.create_task(load())``, unless it is one of the project. It may be one
    when nothing says what the object is, and a class of the project has a method of that name.
    """
    func, name = call.func, symbols.resolve(call.func, scope)
    if name not in names.COROUTINE_CONSUMERS and started_loop(call, scope, symbols) not in {RUNNER_RUN, KEPT_RUNNER}:
        if not isinstance(func, libcst.Attribute) or func.attr.value not in names.COROUTINE_CONSUMER_METHODS:
            return ()
        cls = symbols.type_of(func.value, scope)
        is_named = cls is None and func.attr.value in symbols.method_names
        is_own = cls in symbols.classes or (is_named and not is_runner(func.value, scope, symbols))
        if is_own or symbols.definitions_behind(func, scope):
            return ()
    first = call.args if name == names.GATHER else call.args[:1]
    others = names.COROUTINE_ARGUMENTS
    return tuple(arg for arg in call.args if (arg in first if arg.keyword is None else arg.keyword.value in others))


def is_runner(node: libcst.BaseExpression, scope: Scope, symbols: SymbolIndex) -> bool:
    """Tell whether an object is certainly a task group or an event loop, also as the variable of a ``with``."""
    if isinstance(node, libcst.Name):
        _, bindings = symbols.possible_bindings(node.value, scope)
        given = [
            (getattr(one, "context", getattr(one, "value", None)), getattr(one, "scope", scope)) for one in bindings
        ]
        return bool(given) and all(isinstance(one, libcst.Call) and is_runner(one, at, symbols) for one, at in given)
    return isinstance(node, libcst.Call) and symbols.resolve(node.func, scope) in names.TASK_RUNNERS


def run_in(function: RawFunction, symbols: SymbolIndex) -> list[libcst.BaseExpression]:
    """Return what a function awaits, or gives to what runs a coroutine or many of them."""
    code = _Calls("")
    function.node.body.visit(code)
    given = [arg.value for call in code.others for arg in run_by(call, function.scope, symbols)]
    return [*code.awaited, *given]


def without_await(wrapper: RawFunction, function: str, symbols: SymbolIndex) -> tuple[libcst.Call, ...]:
    """Return the calls of ``function`` that a coroutine neither awaits nor gives to what runs it."""
    code = _Calls(function)
    wrapper.node.body.visit(code)
    run = run_in(wrapper, symbols)
    variables = {node.value for node in run if isinstance(node, libcst.Name)}
    settled = {*run, *(value for name, value in code.assigned if name in variables)}
    return tuple(call for call in code.calls if call not in settled)


def in_threads(wrapper: RawFunction, function: str, symbols: SymbolIndex) -> dict[libcst.Call, libcst.Call]:
    """Return the calls that have a thread call ``function`` in a wrapper, each with the call that the thread makes."""
    code = _Calls(function)
    wrapper.node.body.visit(code)
    made = {call: run_elsewhere(call, lambda node: symbols.resolve(node, wrapper.scope)) for call in code.others}
    for call in code.others:
        if isinstance(call.func, libcst.Call) and symbols.resolve(call.func.func, wrapper.scope) == TO_ASYNC:
            given = argument(call.func, 0, "func")
            made[call] = None if given is None else libcst.Call(given, call.args)
    return {call: one for call, one in made.items() if one is not None and calls_function(one.func, function)}


def gives_to_thread(wrapper: RawFunction, function: str, symbols: SymbolIndex) -> bool:
    """Tell whether a wrapper has a thread or a pool call ``function``, where nothing awaits a coroutine."""
    code = _Calls(function)
    wrapper.node.body.visit(code)
    for call in code.others:
        resolve = partial(symbols.resolve, scope=wrapper.scope)
        made = run_elsewhere(call, resolve) or call_in_started_thread(call, resolve)
        if made is not None and calls_function(made.func, function):
            return True
    return False


def doings(wrapper: RawFunction, function: str, *, of_generator: bool = False) -> tuple[str, ...]:
    """
    Return what a plain wrapper does besides giving back what ``function`` returns, as ends of a sentence.

    That is nothing when each way through it ends in ``return function(...)``, or in ``return x`` after
    ``x = function(...)`` with nothing in between, and none of that is inside a ``with``, a ``try`` or a loop. A call of
    a generator function runs nothing of it, so for one only the use of what it gives counts.
    """
    reader = _Around(function)
    is_open = reader.read(_flat(wrapper.node.body), is_called=False) is not None
    found = [*reader.found, *([RETURNS] if is_open else [])]
    return tuple(dict.fromkeys(doing for doing in found if doing == READS or not of_generator))


def _flat(block: libcst.BaseSuite) -> list[libcst.CSTNode]:
    """Return the statements of a block, those of one line one by one."""
    found: list[libcst.CSTNode] = []
    for statement in block.body:
        found += statement.body if isinstance(statement, libcst.SimpleStatementLine) else [statement]
    return found


def _assigned_name(statement: libcst.CSTNode) -> str | None:
    """Return the one name that a statement assigns a value to."""
    match statement:
        case (
            libcst.Assign(targets=[libcst.AssignTarget(target=libcst.Name(value=name))])
            | libcst.AnnAssign(target=libcst.Name(value=name), value=libcst.BaseExpression())
        ):
            return name
    return None


class _Calls(libcst.CSTVisitor):
    """Collects what some code does with a function that has a name in it."""

    def __init__(self, function: str) -> None:
        super().__init__()
        self.function = function
        self.calls: list[libcst.Call] = []
        self.others: list[libcst.Call] = []
        self.awaited: list[libcst.BaseExpression] = []
        self.assigned: list[tuple[str, libcst.BaseExpression]] = []

    def visit_Call(self, node: libcst.Call) -> None:
        (self.calls if calls_function(node.func, self.function) else self.others).append(node)

    def visit_Await(self, node: libcst.Await) -> None:
        self.awaited.append(node.expression)

    def visit_Assign(self, node: libcst.Assign) -> None:
        if (name := _assigned_name(node)) is not None:
            self.assigned.append((name, node.value))


class _Around:
    """
    Reads the code around the calls of a function, one way through it after the other.

    Each method that reads tells whether the function was called once the code has run, given whether it was before, or
    gives None when the code ends the wrapper.
    """

    def __init__(self, function: str) -> None:
        self.found: list[str] = []
        self._function = function
        self._around: tuple[str, ...] = ()
        """What the code is inside, that does something to a call in it."""
        self._results: set[str] = set()
        """The variables with what the function gave."""

    def read(self, statements: Sequence[libcst.CSTNode], *, is_called: bool) -> bool | None:
        """Read the statements of a block."""
        state: bool | None = is_called
        for statement in statements:
            if state is None:
                break
            state = self._read(statement, is_called=state)
        return state

    def _inside(self, block: libcst.BaseSuite, doings: Sequence[str], *, is_called: bool) -> bool | None:
        outer = self._around
        self._around = (*outer, *doings)
        state = self.read(_flat(block), is_called=is_called)
        self._around = outer
        return state

    def _read(self, statement: libcst.CSTNode, *, is_called: bool) -> bool | None:
        state: bool | None
        match statement:
            case libcst.If(test=test, body=body, orelse=orelse):
                is_called = self._evaluate(test, is_called=is_called)
                ways = [self.read(_flat(body), is_called=is_called)]
                other = [orelse] if isinstance(orelse, libcst.If) else [] if orelse is None else _flat(orelse.body)
                ways.append(self.read(other, is_called=is_called))
                state = _joined(ways)
            case libcst.For(iter=head, body=body, orelse=orelse) | libcst.While(test=head, body=body, orelse=orelse):
                is_called = self._evaluate(head, is_called=is_called)
                inner = self._inside(body, [REPEATS], is_called=is_called)
                state = is_called or bool(inner) or (inner is None and bool(self._calls_in(body)))
                state = state if orelse is None else self.read(_flat(orelse.body), is_called=state)
            case libcst.With(items=items, body=body):
                for item in items:
                    is_called = self._evaluate(item.item, is_called=is_called)
                state = self._inside(body, [HOLDS.format(_code(item.item)) for item in items], is_called=is_called)
            case libcst.Try() | libcst.TryStar():
                state = self._read_try(statement, is_called=is_called)
            case libcst.Match(subject=subject, cases=cases):
                is_called = self._evaluate(subject, is_called=is_called)
                state = _joined([is_called, *(self.read(_flat(one.body), is_called=is_called) for one in cases)])
            case libcst.FunctionDef() | libcst.ClassDef():
                self.found += [CALLS_INSIDE] if self._calls_in(statement) else []
                state = is_called
            case _:
                state = self._read_simple(statement, is_called=is_called)
        return state

    def _read_try(self, statement: libcst.Try | libcst.TryStar, *, is_called: bool) -> bool | None:
        doings = [*([HANDLES] if statement.handlers else []), *([FINISHES] if statement.finalbody is not None else [])]
        state = self._inside(statement.body, doings, is_called=is_called)
        if statement.orelse is not None and state is not None:
            state = self.read(_flat(statement.orelse.body), is_called=state)
        # What a handler, or ``finally``, does after a call is what ``doings`` says of it.
        ways = [self.read(_flat(h.body), is_called=is_called) for h in statement.handlers]
        if statement.finalbody is not None:
            self.read(_flat(statement.finalbody.body), is_called=is_called)
        return _joined([state, *ways])

    def _evaluate(self, node: libcst.CSTNode, *, is_called: bool) -> bool:
        """Read an expression that a statement starts with."""
        if self._calls_in(node):
            self.found += [*self._around, READS]
            return True
        if _reads(node, self._results):
            self.found.append(READS)
        elif is_called:
            self.found.append(RUNS_AFTER)
        return is_called

    def _read_simple(self, statement: libcst.CSTNode, *, is_called: bool) -> bool | None:
        value, name = getattr(statement, "value", None), _assigned_name(statement)
        is_end = isinstance(statement, libcst.Return | libcst.Raise)
        calls = self._calls_in(statement)
        if calls:
            is_kept = name is not None or isinstance(statement, libcst.Return)
            is_whole = is_kept and len(calls) == 1 and value is calls[0]
            self.found += [*self._around, *([] if is_whole else [READS])]
            self._results |= {name} if name is not None else set()
            return None if is_end else True
        is_result = isinstance(value, libcst.Name) and value.value in self._results
        if isinstance(statement, libcst.Return):
            self.found += [] if is_result else [READS if _reads(statement, self._results) else RETURNS]
        elif _reads(statement, self._results):
            self.found.append(READS)
        elif is_called and not isinstance(statement, libcst.Pass | libcst.Continue | libcst.Break):
            self.found.append(RUNS_AFTER)
        return None if is_end else is_called

    def _calls_in(self, node: libcst.CSTNode) -> list[libcst.Call]:
        code = _Calls(self._function)
        node.visit(code)
        return code.calls


def _joined(ways: Sequence[bool | None]) -> bool | None:
    """Return whether the function was called after one of several ways, None when all of them end the wrapper."""
    going = [way for way in ways if way is not None]
    return any(going) if going else None


def _code(node: libcst.BaseExpression) -> str:
    return " ".join(libcst.Module([]).code_for_node(node).split())


def _reads(node: libcst.CSTNode, variables: Collection[str]) -> bool:
    reader = _Names()
    node.visit(reader)
    return not reader.found.isdisjoint(variables)


class _Names(libcst.CSTVisitor):
    def __init__(self) -> None:
        super().__init__()
        self.found: set[str] = set()

    def visit_Name(self, node: libcst.Name) -> None:
        self.found.add(node.value)
