"""
Whether a call of a decorated function still gives the coroutine of the function, once that is converted.

A decorator puts something else in the place of the function. The coroutine comes out of it when it gives the function
back, when its wrapper returns what the function gives and does nothing else with it, or when it has a wrapper of its
own for coroutine functions, which awaits. That is read from the source; for libraries, ``names`` has a list.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.resolve import is_transparent
from kwik_migrate.convert.scopes import Assigned, Defined

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from kwik_migrate.convert.scopes import RawFunction, Scope
    from kwik_migrate.convert.sites import Code, Site
    from kwik_migrate.convert.symbols import FunctionInfo, SymbolIndex


def inner_functions(
    expression: libcst.BaseExpression, raw: RawFunction, symbols: SymbolIndex
) -> list[RawFunction | None]:
    """
    Return the functions defined in ``raw`` that ``expression`` gives, None for anything else.

    It is followed through the variables of the function and through ``functools.wraps(f)(wrapper)`` and the like.
    """
    return list(_given(expression, raw, symbols, set()))


def _given(
    expression: libcst.BaseExpression, raw: RawFunction, symbols: SymbolIndex, seen: set[object]
) -> Iterator[RawFunction | None]:
    match expression:
        case libcst.IfExp(body=left, orelse=right):
            yield from _given(left, raw, symbols, seen)
            yield from _given(right, raw, symbols, seen)
        case libcst.Call(func=func, args=args) if args:
            wraps = isinstance(func, libcst.Call) and symbols.resolve(func.func, raw.scope) == "functools.wraps"
            name = symbols.resolve(func, raw.scope)
            position = 0 if wraps else names.WRAPPER_ARGUMENTS.get(name or "")
            if position is None or len(args) <= position:
                yield None
            else:
                yield from _given(args[position].value, raw, symbols, seen)
        case libcst.Name(value=name) if name in raw.scope.bindings and name not in seen:
            seen.add(name)
            for binding in raw.scope.bindings[name]:
                match binding:
                    case Defined(name=defined):
                        found = symbols.definitions_of(defined, rebound=True)
                        yield from [one for one in found if one.enclosing is raw.scope] or [None]
                    case Assigned(value=value) if value is not None:
                        yield from _given(value, raw, symbols, seen)
                    case _:
                        yield None
        case _:
            yield None


class Decorators:
    """Reads the decorators of the functions of a project."""

    def __init__(self, symbols: SymbolIndex, code: Code) -> None:
        """Read the decorators in ``code``."""
        self._symbols = symbols
        self._awaited = code.awaited
        self._of: dict[Scope, list[Site[libcst.BaseExpression]]] = {}
        for site, info in code.decorators:
            self._of.setdefault(info.scope, []).append(site)
        self._known: dict[Scope, tuple[bool, frozenset[str]]] = {}

    def give_coroutine(self, info: FunctionInfo) -> bool:
        """Tell whether a call of a function gives its coroutine through all its decorators."""
        return self._read(info)[0]

    def wrappers(self, info: FunctionInfo) -> frozenset[str]:
        """Return the wrappers that do so only as long as they stay sync."""
        return self._read(info)[1]

    def _read(self, info: FunctionInfo) -> tuple[bool, frozenset[str]]:
        if info.scope not in self._known:
            wrappers: set[str] = set()
            is_given = all([self._passes(site, wrappers) for site in self._of.get(info.scope, ())])  # noqa: C419
            self._known[info.scope] = is_given, frozenset(wrappers)
        return self._known[info.scope]

    def _passes(self, site: Site[libcst.BaseExpression], wrappers: set[str]) -> bool:
        node, symbols = site.node, self._symbols
        func = node.func if isinstance(node, libcst.Call) else node
        name = symbols.resolve(func, site.scope) or ""
        if is_transparent(name, symbols) or name in names.COROUTINE_DECORATORS:
            return True
        found: Sequence[RawFunction | None] = symbols.definitions_behind(func, site.scope)
        if isinstance(node, libcst.Call):
            found = [
                inner
                for raw in found
                if raw
                for value in raw.returned
                for inner in inner_functions(value, raw, symbols)
            ]
        return bool(found) and all(raw is not None and self._gives_back(raw, wrappers) for raw in found)

    def _gives_back(self, decorator: RawFunction, wrappers: set[str]) -> bool:
        """Tell whether a decorator gives the function it gets, or a wrapper that gives its coroutine."""
        positions = [param.name.value for kind, param in decorator.parameters if kind.startswith("positional")]
        position = int(decorator.scope.owner is not None)
        if (
            len(positions) <= position
            or not decorator.returned
            or decorator.is_generator
            or decorator.node.asynchronous
        ):
            return False
        function = positions[position]
        if len(decorator.scope.bindings[function]) > 1:
            return False
        others = [
            value for value in decorator.returned if not (isinstance(value, libcst.Name) and value.value == function)
        ]
        found = [inner for value in others for inner in inner_functions(value, decorator, self._symbols)]
        inner = [raw for raw in found if raw is not None]
        if len(inner) < len(found) or not all(self._is_plain(raw, function) for raw in inner):
            return False
        asynchronous = [raw for raw in inner if raw.node.asynchronous is not None]
        if asynchronous:
            calls = [call for raw in asynchronous for call in _Calls.of(raw, function).calls]
            return self._asks(decorator, function) and bool(calls) and all(call in self._awaited for call in calls)
        wrappers.update(raw.name for raw in inner)
        return all(_returns_result(raw, function) for raw in inner)

    def _is_plain(self, raw: RawFunction, function: str) -> bool:
        info = self._symbols.function_of[raw.scope]
        is_known = all(is_transparent(decorator, self._symbols) for decorator in info.decorators)
        return is_known and not raw.is_generator and function not in raw.scope.bindings

    def _asks(self, decorator: RawFunction, function: str) -> bool:
        """Tell whether a decorator asks if the function it gets is a coroutine function."""
        code = _Calls(function)
        decorator.node.body.visit(code)
        return any(self._symbols.resolve(call.func, decorator.scope) in names.ASKS_FOR_COROUTINE for call in code.given)


class _Calls(libcst.CSTVisitor):
    """Collects what some code does with the function that has a name in it."""

    def __init__(self, function: str) -> None:
        super().__init__()
        self.function = function
        self.calls: list[libcst.Call] = []
        self.given: list[libcst.Call] = []
        """The calls it is an argument of."""
        self.returned: list[libcst.BaseExpression | None] = []
        self.assigned: list[tuple[str, libcst.BaseExpression]] = []
        self.read: list[str] = []

    @classmethod
    def of(cls, raw: RawFunction, function: str) -> _Calls:
        """Read the body of a function."""
        code = cls(function)
        raw.node.body.visit(code)
        return code

    def visit_Call(self, node: libcst.Call) -> None:
        if isinstance(node.func, libcst.Name) and node.func.value == self.function:
            self.calls.append(node)
        if any(isinstance(arg.value, libcst.Name) and arg.value.value == self.function for arg in node.args):
            self.given.append(node)

    def visit_Return(self, node: libcst.Return) -> None:
        self.returned.append(node.value)

    def visit_Assign(self, node: libcst.Assign) -> None:
        if len(node.targets) == 1 and isinstance(node.targets[0].target, libcst.Name):
            self.assigned.append((node.targets[0].target.value, node.value))

    def visit_Name(self, node: libcst.Name) -> None:
        self.read.append(node.value)


def _returns_result(wrapper: RawFunction, function: str) -> bool:
    """Tell whether all a wrapper returns is what the function gives, of which it does nothing else."""
    code = _Calls.of(wrapper, function)
    results = {name for name, value in code.assigned if value in code.calls}
    given = []
    for value in code.returned:
        if isinstance(value, libcst.Name) and value.value in results:
            # Named where it is assigned and where it is returned, and nowhere else.
            values = [assigned for name, assigned in code.assigned if name == value.value]
            is_only = code.read.count(value.value) == len(values) + code.returned.count(value)
            given += values if is_only else []
        else:
            given.append(value)
    is_all = len(given) == len(code.calls) and all(call in given for call in code.calls)
    return bool(given) and is_all and _always_returns(wrapper.node.body)


def _always_returns(block: libcst.BaseSuite) -> bool:  # noqa: PLR0911
    """Tell whether every way through some code ends in ``return`` or ``raise``."""
    statements = block.body
    if not statements:
        return False
    match last := statements[-1]:
        case libcst.SimpleStatementLine() | libcst.Return() | libcst.Raise():
            final = last.body[-1] if isinstance(last, libcst.SimpleStatementLine) else last
            return isinstance(final, libcst.Return | libcst.Raise)
        case libcst.With(body=body):
            return _always_returns(body)
        case libcst.If(body=body, orelse=orelse):
            while isinstance(orelse, libcst.If):
                if not _always_returns(orelse.body):
                    return False
                orelse = orelse.orelse
            return orelse is not None and _always_returns(body) and _always_returns(orelse.body)
        case libcst.Try(body=body, handlers=handlers, orelse=None):
            return _always_returns(body) and all(_always_returns(handler.body) for handler in handlers)
    return False
