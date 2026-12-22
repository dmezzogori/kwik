"""
The async engines, sessions and session factories that a module or class keeps for all the code that uses them.

One that is used in one event loop fails, or waits for ever, in another. So whoever runs a function in an event loop of
its own, as a task of Celery does, asks here what the function uses of them.
"""

from __future__ import annotations

from dataclasses import astuple
from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.inference import is_none
from kwik_migrate.convert.runners import values_behind
from kwik_migrate.convert.scopes import Assigned, parameters_of
from kwik_migrate.convert.sites import TABLES
from kwik_migrate.convert.tasks import default_factories
from kwik_migrate.convert.uses import CallSite
from kwik_migrate.convert.values import State

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from kwik_migrate.convert.scopes import Binding, Scope
    from kwik_migrate.convert.symbols import FunctionInfo, SymbolIndex
    from kwik_migrate.convert.values import Value


class SharedEngines:
    """Finds where the functions of a project name what is kept for all code."""

    def __init__(self, symbols: SymbolIndex) -> None:
        """Start without having read any function."""
        self._symbols = symbols
        self._found: dict[FunctionInfo, tuple[tuple[CallSite, str], ...]] = {}

    def used_by(self, info: FunctionInfo) -> Sequence[tuple[CallSite, str]]:
        """
        Return the places in a function that name an async engine or the like of a module, or something with one.

        What a function gives under a cache is kept for all as well, as if it were in a variable. An attribute that a
        class only declares is kept by each of its objects. What makes the defaults of a new object is a part of the
        function that makes it, and the default of a parameter is a part of the function, whatever its callers give.
        """
        if info not in self._found:
            self._found[info] = tuple(self._read(info))
        return self._found[info]

    def _read(self, info: FunctionInfo) -> Iterator[tuple[CallSite, str]]:
        symbols, scope = self._symbols, info.scope
        code = [(one, name, scope, one) for one, name in names_in(info.node.body, scope, symbols)]
        around = scope.parent
        for _, param in parameters_of(info.node.params):
            if param.default is not None and around is not None:
                code += [(one, name, around, one) for one, name in names_in(param.default, around, symbols)]
        for call in symbols.raw_functions[scope].calls:
            for factory, at in default_factories(call, scope, symbols):
                code += [(one, name, at, call) for one, name in names_in(factory, at, symbols)]
        for expression, name, at, place in code:
            function, bindings = symbols.functions.get(name), symbols.variable_bindings(name)
            if name.rpartition(".")[0] in symbols.classes:
                bindings = [one for one in bindings if _has_value(one, symbols)]
            if bindings:
                made = [(expression, at)]
            elif function is not None and not names.CACHES.isdisjoint(function.decorators):
                made = [(node, function.scope) for node in symbols.raw_functions[function.scope].returned]
            else:
                continue
            if self._is_made_with_async(made):
                yield CallSite(info.module, *astuple(symbols.span_of(info.module, place))), name

    def _is_made_with_async(self, pending: list[tuple[libcst.BaseExpression, Scope]]) -> bool:
        """
        Tell whether one of some values is an async session, engine or the like in the converted project, or has one.

        The value of a dataclass does not always say what it got by position, so the calls that make an object are read
        too, and so are the items of a table. An object that gives a session to another one counts, since the class of
        that one may be converted for the objects of others.
        """
        symbols, seen = self._symbols, set()
        while pending:
            node, scope = pending.pop()
            value = symbols.origins.value(node, scope)
            if _has_async(value):
                return True
            if node in seen:
                continue
            seen.add(node)
            pending += values_behind(node, scope, symbols)
            if isinstance(node, TABLES):
                pending += [(one.value, scope) for one in node.elements]
            is_call = isinstance(node, libcst.Call)
            is_table = is_call and symbols.resolve(node.func, scope) in names.MAKES_TABLE
            if value.cls is not None:
                pending += self._kept_in(value.cls)
            if is_call and (is_table or value.cls is not None):
                pending += [(arg.value, scope) for arg in node.args]
                for factory, at in default_factories(node, scope, symbols):
                    is_lambda = isinstance(factory, libcst.Lambda)
                    pending.append((factory.body if is_lambda else libcst.Call(factory), at))
                made = symbols.definitions_behind(node.func, scope)
                pending += [(one, function.scope) for function in made for one in function.returned]
        return False

    def _kept_in(self, cls: str) -> Iterator[tuple[libcst.BaseExpression, Scope]]:
        """
        Yield what the methods of a class make for the attributes of an object, without what they are given.

        A session or engine that ``__init__`` makes is left out: it stays sync.
        """
        symbols = self._symbols
        written = (one for name in symbols.written_attributes(cls) for one, _ in symbols.attribute_bindings(cls, name))
        for binding in written:
            if not isinstance(binding, Assigned) or binding.value is None:
                continue
            made = [(binding.value, binding.scope)]
            if isinstance(binding.value, libcst.Name):
                made = [*values_behind(*made[0], symbols)]
            for value, scope in made:
                if not scope.name.endswith(".__init__") or symbols.origins.value(value, scope).cls is not None:
                    yield value, scope


def names_in(node: libcst.CSTNode, scope: Scope, symbols: SymbolIndex) -> Iterator[tuple[libcst.BaseExpression, str]]:
    """Yield the names in some code that stand for something with a full name, each with that one."""
    code = _OwnCode()
    node.visit(code)
    for expression in code.found:
        name = symbols.resolve(expression, scope)
        if name is not None:
            yield expression, name


def _has_value(binding: Binding, symbols: SymbolIndex) -> bool:
    """Tell whether a class gives an attribute a value: not when it declares it, also with None or ``field(...)``."""
    if not isinstance(binding, Assigned):
        return True
    if binding.value is None or is_none(binding.value):
        return False
    called = binding.value.func if isinstance(binding.value, libcst.Call) else binding.value
    return symbols.resolve(called, binding.scope) != "dataclasses.field"


def _has_async(value: Value) -> bool:
    """Tell whether a value is an async session, engine or the like in the converted project, or has one inside."""
    inside = [inner for _, inner in value.given or ()] + ([] if value.item is None else [value.item])
    return value.state == State.ASYNC or any(map(_has_async, inside))


class _OwnCode(libcst.CSTVisitor):
    """Collects the names and attributes in some code, without those of the functions and classes in it."""

    def __init__(self) -> None:
        super().__init__()
        self.found: list[libcst.BaseExpression] = []

    def visit_FunctionDef(self, node: libcst.FunctionDef) -> bool:  # noqa: ARG002
        return False

    def visit_ClassDef(self, node: libcst.ClassDef) -> bool:  # noqa: ARG002
        return False

    def visit_ImportFrom(self, node: libcst.ImportFrom) -> bool:  # noqa: ARG002
        return False

    def visit_Import(self, node: libcst.Import) -> bool:  # noqa: ARG002
        return False

    def visit_Annotation(self, node: libcst.Annotation) -> bool:  # noqa: ARG002
        return False

    def visit_AssignTarget(self, node: libcst.AssignTarget) -> bool:  # noqa: ARG002
        return False

    def visit_Name(self, node: libcst.Name) -> None:
        self.found.append(node)

    def visit_Attribute(self, node: libcst.Attribute) -> bool:
        self.found.append(node)
        node.value.visit(self)
        return False

    def visit_Arg(self, node: libcst.Arg) -> bool:
        node.value.visit(self)
        return False
