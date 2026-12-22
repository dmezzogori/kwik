"""Where the code of a project reads a name."""

from __future__ import annotations

import re
from collections import Counter
from typing import TYPE_CHECKING

import libcst
from libcst.helpers import get_full_name_for_node

from kwik_migrate.convert.calls import CallGraph
from kwik_migrate.convert.inference import argument
from kwik_migrate.convert.scopes import Imported

if TYPE_CHECKING:
    from collections.abc import Collection, Iterator, Mapping

    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.symbols import SymbolIndex


QUOTING = (libcst.Annotation, libcst.Subscript, libcst.TypeAlias)
QUOTING_CALLS = frozenset({"cast", "TypeVar", "NewType", "ForwardRef"})
"""What may have a type in quotes in it, with the functions of ``typing`` that take one."""
READERS = frozenset({"builtins.getattr", "builtins.hasattr"})
"""The functions that read an attribute by its name."""


class NameReader(libcst.CSTVisitor):
    """
    Calls ``read`` for each name that the code reads or assigns, and for each dotted one.

    The names of attributes, keyword arguments, parameters and definitions are none, nor is anything in an ``import``.
    ``read`` gets a dotted name before the names it starts with. With ``symbols``, which parse it, a string is read
    where it may be a type.
    """

    def __init__(self, symbols: SymbolIndex | None = None) -> None:
        """Start outside of any type."""
        super().__init__()
        self._symbols = symbols
        self._quoting = 0

    @staticmethod
    def _is_quoting(node: libcst.CSTNode) -> bool:
        if isinstance(node, libcst.Call):
            return (get_full_name_for_node(node.func) or "").rpartition(".")[2] in QUOTING_CALLS
        return isinstance(node, QUOTING)

    def on_visit(self, node: libcst.CSTNode) -> bool:
        """Note where a type in quotes may be."""
        self._quoting += self._is_quoting(node)
        return super().on_visit(node)

    def on_leave(self, original_node: libcst.CSTNode) -> None:
        """Leave a node."""
        self._quoting -= self._is_quoting(original_node)
        super().on_leave(original_node)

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

    def visit_SimpleString(self, node: libcst.SimpleString) -> None:
        """Read what is in quotes."""
        parsed = None if self._symbols is None or not self._quoting else self._symbols.parse(node)
        if parsed is not None:
            parsed.visit(self)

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


class ScopedReader(NameReader):
    """Reads the names of a module of the index, with the ``scope`` that evaluates each."""

    def __init__(self, symbols: SymbolIndex, module: str) -> None:
        """Start at the top of a module."""
        super().__init__(symbols)
        self.symbols = symbols
        self.scope = symbols.module_scopes[module]

    def visit_body(self, node: libcst.FunctionDef | libcst.ClassDef) -> None:
        """Visit a body in its own scope."""
        outer, self.scope = self.scope, self.symbols.owners[node].scope
        super().visit_body(node)
        self.scope = outer


def count_mentions(symbols: SymbolIndex, wanted: Collection[str]) -> Counter[str]:
    """
    Count the places that name each function, or variable of a module, but for ``def`` and imports.

    Annotations in quotes count too. A place counts for each function it may stand for, and so does a string that is
    the full name of one.
    """
    found: Counter[str] = Counter()
    if wanted:
        last = _with_other_names(symbols, {name.rpartition(".")[2] for name in wanted})
        for module in symbols.index.iter_modules():
            if any(name in module.code for name in last):
                module.wrapper.module.visit(_Mentions(symbols, module.name, wanted, last, found))
    return found


def _with_other_names(symbols: SymbolIndex, names: set[str]) -> set[str]:
    """Return some names with those that they get by ``import ... as``, one after the other, in any module."""
    scopes = [*symbols.module_scopes.values(), *(info.scope for info in symbols.owners.values())]
    renamed = {
        (binding.name, name)
        for scope in scopes
        for name, bindings in scope.bindings.items()
        for binding in bindings
        if isinstance(binding, Imported) and binding.name != name
    }
    while more := {new for old, new in renamed if old in names} - names:
        names |= more
    return names


class _Mentions(ScopedReader):
    def __init__(
        self, symbols: SymbolIndex, module: str, wanted: Collection[str], last: set[str], found: Counter[str]
    ) -> None:
        super().__init__(symbols, module)
        self._wanted = wanted
        self._found = found
        self._last = last
        """The names that may stand for one of those that are wanted."""

    def read(self, node: libcst.Name | libcst.Attribute) -> None:
        if (node.value if isinstance(node, libcst.Name) else node.attr.value) in self._last:
            found = {info.name for info in self.symbols.functions_behind(node, self.scope)}
            found.add(self.symbols.resolve(node, self.scope) or "")
            self._found.update(found.intersection(self._wanted))

    def visit_SimpleString(self, node: libcst.SimpleString) -> None:
        if node.raw_value in self._wanted:
            self._found[node.raw_value] += 1
        else:
            super().visit_SimpleString(node)


def names_taken(symbols: SymbolIndex) -> Mapping[str, set[str]]:
    """Return the names of each module that other code imports from it, or reads as its attributes."""
    if symbols.names_taken is None:
        found: dict[str, set[str]] = {}
        for module, name in (*_imported_names(symbols), *_names_read(symbols)):
            found.setdefault(module, set()).add(name)
        symbols.names_taken = found
    return symbols.names_taken


def _imported_names(symbols: SymbolIndex) -> Iterator[tuple[str, str]]:
    """Yield each name that a ``from`` import takes, with the module; ``*`` takes all."""
    scopes = [*symbols.module_scopes.values(), *(info.scope for info in symbols.owners.values())]
    for scope in scopes:
        for bindings in scope.bindings.values():
            for binding in bindings:
                if isinstance(binding, Imported) and binding.name is not None and binding.path is not None:
                    yield binding.path, binding.name
        for path, _ in scope.stars:
            if path in symbols.module_scopes:
                yield from ((path, name) for name in symbols.module_scopes[path].bindings)


def _names_read(symbols: SymbolIndex) -> Iterator[tuple[str, str]]:
    """Yield each imported name that is read as the attribute of a module, with the module."""
    imported = {
        name
        for scope in symbols.module_scopes.values()
        for name, bindings in scope.bindings.items()
        if any(isinstance(binding, Imported) for binding in bindings)
    }
    code = CallGraph.build(symbols).code
    read = [(site.node.value, site.node.attr.value, site.scope) for site in code.reads]
    for site in code.calls:
        if isinstance(site.node.func, libcst.Attribute):
            read.append((site.node.func.value, site.node.func.attr.value, site.scope))
        name = argument(site.node, 1)
        if isinstance(name, libcst.SimpleString) and symbols.resolve(site.node.func, site.scope) in READERS:
            read.append((site.node.args[0].value, name.raw_value, site.scope))
    quoted = re.compile(rf"""["'][^"'\n]*\.(?:{"|".join(sorted(imported))})\b""")
    for module in symbols.index.iter_modules():
        if quoted.search(module.code):
            module.wrapper.module.visit(quotes := _Quoted(symbols, module.name))
            read += quotes.found
    for node, name, scope in read:
        if name in imported and (module := symbols.resolve(node, scope)) in symbols.module_scopes:
            yield module, name


class _Quoted(ScopedReader):
    """Finds the attributes that types in quotes read."""

    def __init__(self, symbols: SymbolIndex, module: str) -> None:
        super().__init__(symbols, module)
        self.found: list[tuple[libcst.BaseExpression, str, Scope]] = []
        self._is_in_quotes = False

    def visit_SimpleString(self, node: libcst.SimpleString) -> None:
        outer, self._is_in_quotes = self._is_in_quotes, True
        super().visit_SimpleString(node)
        self._is_in_quotes = outer

    def read(self, node: libcst.Name | libcst.Attribute) -> None:
        if self._is_in_quotes and isinstance(node, libcst.Attribute):
            self.found.append((node.value, node.attr.value, self.scope))
