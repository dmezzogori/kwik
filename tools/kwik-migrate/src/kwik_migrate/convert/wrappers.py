"""
What the wrapper of a decorator does with the function it is around.

Once the function is a coroutine, a wrapper that does not await gets the coroutine and not its result, before any of it
has run. Only a wrapper that gives it back at once is still right: what it catches, times, locks or repeats is over by
then. So everything else that it does counts, but for the preparation of the arguments.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert import names

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Sequence

    from kwik_migrate.convert.scopes import RawFunction, Scope
    from kwik_migrate.convert.symbols import SymbolIndex

HANDLES = "handles what it raises"
FINISHES = "runs `finally` after it"
REPEATS = "repeats it"
HOLDS = "keeps `{}` open around it"
RUNS_BEFORE = "runs code before it"
RUNS_AFTER = "runs code after it"
READS = "works on what it gives"
RETURNS = "may return something else"
NOT_AWAITED = "does not await it"


def calls_of(wrapper: RawFunction, function: str) -> tuple[libcst.Call, ...]:
    """Return the calls of ``function``, a name that the wrapper has from the decorator, in the order of the source."""
    code = _Calls(function)
    wrapper.node.body.visit(code)
    return tuple(code.calls)


def without_await(wrapper: RawFunction, function: str, symbols: SymbolIndex) -> tuple[libcst.Call, ...]:
    """Return the calls of ``function`` that a coroutine neither awaits nor gives to what runs it."""
    code = _Calls(function)
    wrapper.node.body.visit(code)
    run = [*code.awaited]
    for call in code.others:
        method = call.func.attr.value if isinstance(call.func, libcst.Attribute) else ""
        name = symbols.resolve(call.func, wrapper.scope)
        if name in names.COROUTINE_CONSUMERS or method in names.COROUTINE_CONSUMER_METHODS:
            run += [arg.value for arg in call.args]
    variables = {node.value for node in run if isinstance(node, libcst.Name)}
    settled = {*run, *(value for name, value in code.assigned if name in variables)}
    return tuple(call for call in code.calls if call not in settled)


def doings(wrapper: RawFunction, function: str, symbols: SymbolIndex) -> tuple[str, ...]:
    """
    Return what a plain wrapper does besides giving back what ``function`` returns, as ends of a sentence.

    That is nothing when it ends in ``return function(...)``, or in ``return x`` right after ``x = function(...)``, and
    all before it only prepares the arguments.
    """
    statements = _flat(wrapper.node.body)
    preparation = _Preparation(wrapper, function, symbols)
    match statements:
        case [*before, libcst.Return(value=libcst.Call() as call)]:
            pass
        case [*before, first, libcst.Return(value=libcst.Name(value=name))] if name == _assigned_name(first):
            call = first.value  # type: ignore[union-attr]
        case _:
            before, call = [], None
    if isinstance(call, libcst.Call) and _is_name(call.func, function):
        is_pure = all(preparation.is_pure(arg.value) for arg in call.args)
        if is_pure and all(map(preparation.accepts, before)):
            return ()
    reader = _Around(function, preparation)
    wrapper.node.body.visit(reader)
    found = tuple(dict.fromkeys(reader.found))
    return found or (() if _always_returns(statements) else (RETURNS,))


def _is_name(node: libcst.CSTNode | None, name: str) -> bool:
    return isinstance(node, libcst.Name) and node.value == name


def _flat(block: libcst.BaseSuite) -> list[libcst.CSTNode]:
    """Return the statements of a block, those of one line one by one."""
    found: list[libcst.CSTNode] = []
    for statement in block.body:
        found += statement.body if isinstance(statement, libcst.SimpleStatementLine) else [statement]
    return found


def _always_returns(statements: Sequence[libcst.CSTNode]) -> bool:
    match statements:
        case [*_, libcst.Return()]:
            return True
        case [*_, libcst.If(body=body, orelse=libcst.If() as orelse)]:
            return _always_returns(_flat(body)) and _always_returns([orelse])
        case [*_, libcst.If(body=body, orelse=libcst.Else(body=orelse))]:
            return _always_returns(_flat(body)) and _always_returns(_flat(orelse))
    return False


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
        (self.calls if _is_name(node.func, self.function) else self.others).append(node)

    def visit_Await(self, node: libcst.Await) -> None:
        self.awaited.append(node.expression)

    def visit_Assign(self, node: libcst.Assign) -> None:
        if (name := _assigned_name(node)) is not None:
            self.assigned.append((name, node.value))


class _Preparation:
    """Tells the code that only prepares arguments: it reads names and changes the wrapper's own containers."""

    def __init__(self, wrapper: RawFunction, function: str, symbols: SymbolIndex) -> None:
        self._scope: Scope = wrapper.scope
        self._function = function
        self._symbols = symbols
        self._containers = {param.name.value for kind, param in wrapper.parameters if kind.startswith("var_")}

    def accepts(self, statement: libcst.CSTNode) -> bool:
        """Tell whether a statement is of that kind; a container that it makes is one from there on."""
        match statement:
            case libcst.Pass() | libcst.Continue() | libcst.Break():
                return True
            case libcst.Expr(value=value):
                return self.is_pure(value)
            case libcst.If(test=test, body=body, orelse=orelse):
                blocks = [
                    body,
                    *([] if orelse is None else [orelse.body if isinstance(orelse, libcst.Else) else orelse]),
                ]
                return self.is_pure(test) and all(self._accepts_all(block) for block in blocks)
            case libcst.Assign(targets=targets, value=value):
                is_own = all(self._is_target(target.target) for target in targets)
            case libcst.AnnAssign(target=target, value=value) | libcst.AugAssign(target=target, value=value):
                is_own = self._is_target(target)
            case _:
                return False
        if (name := _assigned_name(statement)) is not None and self._makes_container(value):
            self._containers.add(name)
        elif name is not None:
            self._containers.discard(name)
        return is_own and (value is None or self.is_pure(value))

    def _accepts_all(self, block: libcst.CSTNode) -> bool:
        return self.accepts(block) if isinstance(block, libcst.If) else all(map(self.accepts, _flat(block)))

    def _is_target(self, target: libcst.BaseExpression) -> bool:
        match target:
            case libcst.Name(value=name):
                return name != self._function and name not in self._scope.redirects
            case libcst.Tuple(elements=elements) | libcst.List(elements=elements):
                return all(self._is_target(element.value) for element in elements)
            case libcst.Subscript(value=libcst.Name(value=name)):
                return name in self._containers
        return False

    def _makes_container(self, value: libcst.BaseExpression | None) -> bool:
        match value:
            case libcst.Dict() | libcst.List() | libcst.Tuple() | libcst.Set():
                return True
            case libcst.Subscript(value=libcst.Name(value=name)):
                return name in self._containers and isinstance(value.slice[0].slice, libcst.Slice)
            case libcst.Call(func=func):
                return self._symbols.resolve(func, self._scope) in names.CONTAINERS
        return False

    def is_pure(self, expression: libcst.BaseExpression) -> bool:
        """Tell whether evaluating an expression runs no code of the project or of a library that is not known."""
        reader = _Impure(self)
        expression.visit(reader)
        return not reader.found

    def is_pure_call(self, call: libcst.Call) -> bool:
        """Tell whether a call is one of a plain function of Python, or of a method of one of the containers."""
        match call.func:
            case libcst.Attribute(value=libcst.Name(value=name), attr=libcst.Name(value=method)):
                if name in self._containers:
                    return method in names.CONTAINER_METHODS
        return self._symbols.resolve(call.func, self._scope) in names.PURE_CALLS


class _Impure(libcst.CSTVisitor):
    def __init__(self, preparation: _Preparation) -> None:
        super().__init__()
        self.found = False
        self._preparation = preparation

    def visit_Call(self, node: libcst.Call) -> None:
        self.found = self.found or not self._preparation.is_pure_call(node)

    def visit_Await(self, node: libcst.Await) -> None:  # noqa: ARG002
        self.found = True

    def visit_Yield(self, node: libcst.Yield) -> None:  # noqa: ARG002
        self.found = True


class _Around(libcst.CSTVisitor):
    """Collects what the code around the calls of a function does."""

    def __init__(self, function: str, preparation: _Preparation) -> None:
        super().__init__()
        self.found: list[str] = []
        self._function = function
        self._preparation = preparation
        self._around: list[str] = []
        self._results: set[str] = set()
        self._is_called = False
        self._is_covered = False
        """The code is that of a handler, or of ``finally``, of a call."""

    def _enter(self, *doings: str) -> None:
        self._around += doings

    def _leave(self, count: int = 1) -> None:
        del self._around[len(self._around) - count :]

    # -- what a call is inside ---------------------------------------------------------------------------------

    def visit_For_body(self, node: libcst.For) -> None:  # noqa: ARG002
        self._enter(REPEATS)

    def leave_For_body(self, node: libcst.For) -> None:  # noqa: ARG002
        self._leave()

    def visit_While_body(self, node: libcst.While) -> None:  # noqa: ARG002
        self._enter(REPEATS)

    def leave_While_body(self, node: libcst.While) -> None:  # noqa: ARG002
        self._leave()

    def visit_Try_body(self, node: libcst.Try) -> None:
        self._enter(*_of_try(node))

    def leave_Try_body(self, node: libcst.Try) -> None:
        self._leave(len(_of_try(node)))
        self._is_covered = bool(self._calls_in(node.body))

    def leave_Try(self, original_node: libcst.Try) -> None:  # noqa: ARG002
        self._is_covered = False

    def visit_With_body(self, node: libcst.With) -> None:
        self._enter(*(HOLDS.format(_code(item.item)) for item in node.items))

    def leave_With_body(self, node: libcst.With) -> None:
        self._leave(len(node.items))

    # -- statements --------------------------------------------------------------------------------------------

    def visit_If(self, node: libcst.If) -> None:
        if not self._preparation.is_pure(node.test):
            self._add([RUNS_AFTER if self._is_called else RUNS_BEFORE])

    def visit_SimpleStatementLine(self, node: libcst.SimpleStatementLine) -> bool:
        for statement in node.body:
            self._read(statement)
        return False

    def visit_SimpleStatementSuite(self, node: libcst.SimpleStatementSuite) -> bool:
        for statement in node.body:
            self._read(statement)
        return False

    def visit_FunctionDef(self, node: libcst.FunctionDef) -> bool:
        if self._calls_in(node):
            self._add([RUNS_BEFORE])
        return False

    def _calls_in(self, node: libcst.CSTNode) -> list[libcst.Call]:
        code = _Calls(self._function)
        node.visit(code)
        return code.calls

    def _add(self, doings: Iterable[str]) -> None:
        self.found += doings

    def _read(self, statement: libcst.CSTNode) -> None:
        calls = self._calls_in(statement)
        value = getattr(statement, "value", None)
        if calls:
            self._is_called = True
            self._add(self._around)
            is_whole = len(calls) == 1 and value is calls[0]
            name = _assigned_name(statement)
            if is_whole and not all(self._preparation.is_pure(arg.value) for arg in calls[0].args):
                self._add([RUNS_BEFORE])
            if name is not None:
                self._results.add(name)
            if not is_whole or (name is None and not isinstance(statement, libcst.Return)):
                self._add([READS])
        elif isinstance(statement, libcst.Return):
            if not (isinstance(value, libcst.Name) and value.value in self._results):
                self._add([READS if _reads(statement, self._results) else RETURNS])
        elif _reads(statement, self._results):
            self._add([READS])
        elif not self._is_covered and not self._preparation.accepts(statement):
            self._add([RUNS_AFTER if self._is_called else RUNS_BEFORE])


def _of_try(node: libcst.Try) -> Sequence[str]:
    return [*([HANDLES] if node.handlers else []), *([FINISHES] if node.finalbody is not None else [])]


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
