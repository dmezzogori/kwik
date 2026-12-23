"""
What code keeps in a table, a ``global`` variable or an attribute, and where that is read.

An engine is followed into a table of a module, but not when a function gets it: of ``def put(name, value)`` with
``TABLE[name] = value``, no call says what the table holds.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert.mentions import NameReader
from kwik_migrate.convert.scopes import ADDING, Assigned
from kwik_migrate.convert.sites import Site

if TYPE_CHECKING:
    from collections.abc import Iterator

    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.sites import Code
    from kwik_migrate.convert.symbols import SymbolIndex


@dataclass(frozen=True, eq=False)
class KeptValue:
    """A value that some code gives a variable or attribute, or puts in the table that this one has."""

    target: libcst.Name | libcst.Attribute
    value: Site[libcst.BaseExpression]
    is_table: bool


def kept_values(symbols: SymbolIndex, code: Code) -> Iterator[KeptValue]:
    """
    Yield what code puts in tables and attributes, and what functions put in variables of their module.

    An attribute that a constructor of the project sets is left out: what the object is made with is followed.
    """
    for target, value in code.stored:
        match target:
            case libcst.Attribute() if not (
                value.caller.endswith(".__init__") and _is_of_project(target, value, symbols)
            ):
                yield KeptValue(target, value, is_table=False)
            case libcst.Subscript(value=libcst.Name() | libcst.Attribute() as table):
                yield KeptValue(table, value, is_table=True)
    for site in code.calls:
        match site.node:
            case libcst.Call(func=libcst.Attribute(value=table, attr=libcst.Name(value=method)), args=[*_, last]) if (
                method in ADDING and isinstance(table, libcst.Name | libcst.Attribute)
            ):
                yield KeptValue(table, replace(site, node=last.value, anchor=last.value), is_table=True)
    for function, info in symbols.function_of.items():
        for name, scope in function.redirects.items():
            for binding in scope.bindings.get(name, ()):
                if isinstance(binding, Assigned) and binding.scope is function and binding.value is not None:
                    value = Site(binding.value, function.module, function, info, binding.value)
                    yield KeptValue(libcst.Name(name), value, is_table=False)


def is_followed(kept: KeptValue, symbols: SymbolIndex) -> bool:
    """Tell whether what code makes and puts there is known where it is read: not what a function gets for it."""
    return isinstance(kept.target, libcst.Name) or (
        not kept.is_table and _is_of_project(kept.target, kept.value, symbols)
    )


def _is_of_project(target: libcst.Attribute, value: Site[libcst.BaseExpression], symbols: SymbolIndex) -> bool:
    return _class_of(target.value, value.scope, symbols) in symbols.classes


class _Reads(NameReader):
    """Collects the names and dotted names that code reads, and not those that it assigns."""

    def __init__(self) -> None:
        super().__init__()
        self.found: list[libcst.Name | libcst.Attribute] = []

    def read(self, node: libcst.Name | libcst.Attribute) -> None:
        self.found.append(node)

    def visit_AssignTarget(self, node: libcst.AssignTarget) -> bool:  # noqa: ARG002
        return False

    def visit_NameItem(self, node: libcst.NameItem) -> bool:  # noqa: ARG002
        return False  # one of ``global``


def reads(kept: KeptValue, node: libcst.CSTNode, scope: Scope, symbols: SymbolIndex) -> bool:
    """Tell whether some code reads what a value is put in: the same variable, or attribute of the same class."""
    node.visit(found := _Reads())
    return any(one is not kept.target and _is_same(kept, one, scope, symbols) for one in found.found)


def _is_same(kept: KeptValue, node: libcst.Name | libcst.Attribute, scope: Scope, symbols: SymbolIndex) -> bool:
    target, at = kept.target, kept.value.scope
    if isinstance(target, libcst.Name) or not isinstance(node, libcst.Attribute):
        name = symbols.resolve(target, at)
        return bool(symbols.variable_bindings(name)) and symbols.resolve(node, scope) == name
    if node.attr.value != target.attr.value:
        return False
    own, other = _class_of(target.value, at, symbols), _class_of(node.value, scope, symbols)
    if own is None or other is None:  # of ``app.state`` nothing says the class
        return _last(target.value) == _last(node.value)
    return symbols.is_subclass(own, other) or symbols.is_subclass(other, own)


def _class_of(node: libcst.BaseExpression, scope: Scope, symbols: SymbolIndex) -> str | None:
    """Return the class of an object, or the one that an expression names."""
    classes, _ = symbols.classes_read(node, scope)
    return classes[0] if classes else symbols.type_of(node, scope)


def _last(node: libcst.BaseExpression) -> str | None:
    """Return the last name of a dotted one."""
    match node:
        case libcst.Name(value=name) | libcst.Attribute(attr=libcst.Name(value=name)):
            return name
    return None
