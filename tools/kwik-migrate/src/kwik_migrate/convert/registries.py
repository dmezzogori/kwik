"""
Where a decorator of the project keeps the function it is written on, or gives it to other code.

``@on("created")`` gives the function back and may put it in a table as well: what calls it from there does not name the
function. The same goes for the wrapper that a decorator makes, and for any other function in it that has the function
in its code. What the decorator only reads of the function, or sets on it, does not count.

Not seen: a function that is kept only once its wrapper runs, and one that a decorator of a library keeps.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.tables import parameter_of

if TYPE_CHECKING:
    from collections.abc import Callable, Collection

    from kwik_migrate.convert.decorators import Decorators
    from kwik_migrate.convert.scopes import RawFunction, Scope
    from kwik_migrate.convert.symbols import SymbolIndex

READS = names.ONLY_READ | names.ONLY_LOOKED_AT
"""The functions that say something of one they are given."""


@dataclass(frozen=True, eq=False)
class Place:
    """Some code of ``scope`` that has the function."""

    scope: Scope
    node: libcst.BaseExpression


class Registries:
    """Finds the places in the decorators of a project that keep a function."""

    def __init__(self, symbols: SymbolIndex, decorators: Decorators, runs: Callable[[RawFunction, str], bool]) -> None:
        """
        Read the ``decorators`` of a project.

        ``runs`` tells whether a function calls the one that it is given as a parameter without awaiting it.
        """
        self._symbols = symbols
        self._decorators = decorators
        self._runs = runs
        self._found: dict[tuple[RawFunction, str], list[Place]] = {}

    def places_of(self, function: str) -> list[Place]:
        """Return the places where the decorators of ``function`` keep it or give it away."""
        applied = [
            one
            for raw in self._symbols.definitions_of(function, rebound=True)
            for one in self._decorators.applied(self._symbols.function_of[raw.scope])
        ]
        return list(dict.fromkeys(place for one in applied for place in self._find(*one)))

    def _find(self, function: RawFunction, parameter: str) -> list[Place]:
        """Return where the code of ``function`` keeps what it is given as a parameter."""
        key = (function, parameter)
        if key not in self._found:
            self._found[key] = []  # for a function that gives it to itself
            reader = _Keeps(self._symbols, function, self._names_with(function, parameter), self._given)
            function.node.body.visit(reader)
            self._found[key] = reader.found
        return self._found[key]

    def _names_with(self, function: RawFunction, parameter: str) -> set[str]:
        """Return the parameter, with the functions defined in ``function`` that have it in their code."""
        inner = [raw.node for raw in self._symbols.raw_functions.values() if raw.enclosing is function.scope]
        found = {parameter}
        while more := {node.name.value for node in inner if _reads(node.body, found)} - found:
            found |= more
        return found

    def _given(self, call: libcst.Call, arg: libcst.Arg, scope: Scope) -> list[Place]:
        """Return the places where a call keeps its argument, in the code of what it calls when that is seen."""
        definitions = self._symbols.definitions_behind(call.func, scope)
        if len(definitions) != 1:
            return [Place(scope, arg.value)]
        is_bound = definitions[0].scope.owner is not None and isinstance(call.func, libcst.Attribute)
        parameter = parameter_of(definitions[0], call, arg.value, is_bound=is_bound)
        if parameter is None or self._runs(definitions[0], parameter):
            return [Place(scope, arg.value)]
        return self._find(definitions[0], parameter)


def _has_text(call: libcst.Call) -> bool:
    """Tell whether a call gets a text before the other arguments, as that of a logger does."""
    texts = libcst.SimpleString | libcst.FormattedString | libcst.ConcatenatedString
    return any(isinstance(arg.value, texts) for arg in call.args[:2])


def _reads(node: libcst.CSTNode, wanted: Collection[str]) -> bool:
    """Tell whether some code has one of these names in it."""
    reader = _Names()
    node.visit(reader)
    return not reader.found.isdisjoint(wanted)


class _Names(libcst.CSTVisitor):
    def __init__(self) -> None:
        super().__init__()
        self.found: set[str] = set()

    def visit_Name(self, node: libcst.Name) -> None:
        self.found.add(node.value)


class _Carries(libcst.CSTVisitor):
    """Looks for a function, under one of its ``names``, in what an expression gives: not where it is only read."""

    def __init__(self, symbols: SymbolIndex, scope: Scope, wanted: Collection[str]) -> None:
        super().__init__()
        self.found = False
        self._symbols = symbols
        self._scope = scope
        self._names = wanted

    def visit_Name(self, node: libcst.Name) -> None:
        self.found = self.found or node.value in self._names

    def visit_Attribute(self, node: libcst.Attribute) -> bool:
        if node.attr.value == "__call__":
            node.value.visit(self)
        return False

    def visit_Call(self, node: libcst.Call) -> bool:
        if self._symbols.resolve(node.func, self._scope) not in READS:
            for arg in node.args:
                arg.value.visit(self)
        return False

    def visit_Lambda(self, node: libcst.Lambda) -> bool:
        self.found = self.found or _reads(node.body, self._names)
        return False

    def visit_Subscript(self, node: libcst.Subscript) -> bool:
        node.value.visit(self)
        return False

    def visit_Comparison(self, node: libcst.Comparison) -> bool:  # noqa: ARG002
        return False

    def visit_FormattedString(self, node: libcst.FormattedString) -> bool:  # noqa: ARG002
        return False


class _Keeps(libcst.CSTVisitor):
    """
    Looks for the statements of a function that keep another one, or give it to a call.

    What a library gives back for it may be around it, so a call of one counts only when nothing uses its result.
    """

    def __init__(
        self,
        symbols: SymbolIndex,
        function: RawFunction,
        wanted: set[str],
        given: Callable[[libcst.Call, libcst.Arg, Scope], list[Place]],
    ) -> None:
        super().__init__()
        self.found: list[Place] = []
        self._symbols = symbols
        self._scope = function.scope
        self._names = wanted
        self._given = given

    def _carries(self, node: libcst.BaseExpression) -> bool:
        reader = _Carries(self._symbols, self._scope, self._names)
        node.visit(reader)
        return reader.found

    def _is_of_it(self, node: libcst.BaseExpression) -> bool:
        """Tell whether an attribute or item is one of the function itself."""
        while isinstance(node, libcst.Attribute | libcst.Subscript):
            node = node.value
        return isinstance(node, libcst.Name) and node.value in self._names

    def _assign(self, target: libcst.BaseExpression, value: libcst.BaseExpression | None) -> None:
        if value is None or self._is_of_it(target) or not self._carries(value):
            return
        if isinstance(target, libcst.Name) and target.value not in self._scope.redirects:
            self._names.add(target.value)
        else:
            self.found.append(Place(self._scope, value))

    def visit_FunctionDef(self, node: libcst.FunctionDef) -> bool:  # noqa: ARG002
        return False

    def visit_Assign(self, node: libcst.Assign) -> None:
        for target in node.targets:
            self._assign(target.target, node.value)

    def visit_AnnAssign(self, node: libcst.AnnAssign) -> None:
        self._assign(node.target, node.value)

    def visit_AugAssign(self, node: libcst.AugAssign) -> None:
        self._assign(node.target, node.value)

    def visit_Call(self, node: libcst.Call) -> None:
        """Read what a function of the project does with it, whatever is done with what that one gives."""
        if self._is_own(node):
            self._give(node)

    def _is_own(self, call: libcst.Call) -> bool:
        return len(self._symbols.definitions_behind(call.func, self._scope)) == 1

    def _give(self, call: libcst.Call) -> None:
        for arg in call.args:
            if self._carries(arg.value):
                self.found += self._given(call, arg, self._scope)

    def visit_Expr(self, node: libcst.Expr) -> None:
        call = node.value
        if not isinstance(call, libcst.Call) or self._is_own(call):
            return
        name = self._symbols.resolve(call.func, self._scope)
        if name in READS or (name == "builtins.setattr" and call.args and self._is_of_it(call.args[0].value)):
            return
        if isinstance(call.func, libcst.Attribute) and call.func.attr.value in names.LOG_METHODS and _has_text(call):
            return
        self._give(call)
