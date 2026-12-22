"""Where the code of a project reads a name."""

from __future__ import annotations

from collections import Counter
from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert.scopes import Imported

if TYPE_CHECKING:
    from collections.abc import Collection

    from kwik_migrate.convert.symbols import SymbolIndex


QUOTING = (libcst.Annotation, libcst.Subscript, libcst.TypeAlias)
"""What may have a type in quotes in it."""


def is_read(node: libcst.CSTNode, parent: libcst.CSTNode) -> bool:
    """
    Tell whether a name in ``parent`` stands for something that the code uses.

    The names of attributes, keyword arguments, parameters and definitions do not, nor do those that an ``import``, an
    assignment or an ``as`` binds.
    """
    match parent:
        case libcst.Attribute(value=value) | libcst.Arg(value=value):
            return node is value
        case libcst.Param(name=name) | libcst.FunctionDef(name=name) | libcst.ClassDef(name=name):
            return node is not name
    return not isinstance(parent, libcst.ImportAlias | libcst.ImportFrom | libcst.AsName | libcst.AssignTarget)


class NameReader(libcst.CSTVisitor):
    """
    Calls ``read`` for each name that the code reads or assigns, and for each dotted one.

    The names of attributes, keyword arguments, parameters and definitions are none, nor is anything in an ``import``.
    ``read`` gets a dotted name before the names it starts with.
    """

    def read(self, node: libcst.Name | libcst.Attribute) -> None:
        """Take a name."""
        raise NotImplementedError

    def visit_Name(self, node: libcst.Name) -> None:
        """Read a name."""
        self.read(node)

    def visit_Attribute(self, node: libcst.Attribute) -> bool:
        """Read a dotted name, then what it starts with."""
        self.read(node)
        node.value.visit(self)
        return False

    def visit_Import(self, node: libcst.Import) -> bool:  # noqa: ARG002
        """Leave out the names in it."""
        return False

    def visit_ImportFrom(self, node: libcst.ImportFrom) -> bool:  # noqa: ARG002
        """Leave out the names in it."""
        return False

    def visit_Arg(self, node: libcst.Arg) -> bool:
        """Leave out the keyword."""
        node.value.visit(self)
        return False

    def visit_Param(self, node: libcst.Param) -> bool:
        """Leave out the name."""
        for part in (node.annotation, node.default):
            if part is not None:
                part.visit(self)
        return False

    def visit_FunctionDef(self, node: libcst.FunctionDef) -> bool:
        """Visit the header, then the body."""
        for part in (*node.decorators, node.type_parameters, node.params, node.returns):
            if part is not None:
                part.visit(self)
        self.visit_body(node)
        return False

    def visit_ClassDef(self, node: libcst.ClassDef) -> bool:
        """Visit the header, then the body."""
        for part in (*node.decorators, node.type_parameters, *node.bases, *node.keywords):
            if part is not None:
                part.visit(self)
        self.visit_body(node)
        return False

    def visit_body(self, node: libcst.FunctionDef | libcst.ClassDef) -> None:
        """Visit the body of a function or class."""
        node.body.visit(self)


def count_mentions(symbols: SymbolIndex, wanted: Collection[str]) -> Counter[str]:
    """
    Count the places that name each function, or variable of a module, but for ``def`` and imports.

    Annotations in quotes count too. A place counts for each function it may stand for, and so does a string that is
    the full name of one.
    """
    found: Counter[str] = Counter()
    if wanted:
        last = {name.rpartition(".")[2] for name in wanted}
        for module in symbols.index.iter_modules():
            mentions = _Mentions(symbols, module.name, wanted, last, found)
            if any(name in module.code for name in mentions.names):
                module.wrapper.module.visit(mentions)
    return found


class _Mentions(NameReader):
    def __init__(
        self, symbols: SymbolIndex, module: str, wanted: Collection[str], last: set[str], found: Counter[str]
    ) -> None:
        super().__init__()
        self._symbols = symbols
        self._wanted = wanted
        self._found = found
        self._scope = symbols.module_scopes[module]
        own = [self._scope, *(info.scope for info in symbols.owners.values() if info.module == module)]
        self.names = last | {
            name
            for scope in own
            for name, bindings in scope.bindings.items()
            if any(isinstance(binding, Imported) and binding.name in last for binding in bindings)
        }
        """The names that may stand for one of those that are wanted here."""
        self._type_depth = 0

    def read(self, node: libcst.Name | libcst.Attribute) -> None:
        if (node.value if isinstance(node, libcst.Name) else node.attr.value) in self.names:
            found = {info.name for info in self._symbols.functions_behind(node, self._scope)}
            found.add(self._symbols.resolve(node, self._scope) or "")
            self._found.update(found.intersection(self._wanted))

    def visit_SimpleString(self, node: libcst.SimpleString) -> None:
        if node.raw_value in self._wanted:
            self._found[node.raw_value] += 1
        elif self._type_depth and (parsed := self._symbols.parse(node)) is not None:
            parsed.visit(self)

    def on_visit(self, node: libcst.CSTNode) -> bool:
        """Note where a type in quotes may be."""
        self._type_depth += isinstance(node, QUOTING)
        return super().on_visit(node)

    def on_leave(self, original_node: libcst.CSTNode) -> None:
        self._type_depth -= isinstance(original_node, QUOTING)
        super().on_leave(original_node)

    def visit_body(self, node: libcst.FunctionDef | libcst.ClassDef) -> None:
        outer, self._scope = self._scope, self._symbols.owners[node].scope
        super().visit_body(node)
        self._scope = outer
