"""The names in an annotation that say what its value is, or what is in it."""

from __future__ import annotations

from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.inference import ITEM_TYPES, UNIONS, WRAPPERS, is_container

if TYPE_CHECKING:
    from collections.abc import Iterator

    from kwik_migrate.convert.scopes import Scope
    from kwik_migrate.convert.symbols import SymbolIndex


def type_names(node: libcst.BaseExpression, scope: Scope, symbols: SymbolIndex) -> Iterator[libcst.BaseExpression]:
    """
    Yield the names, plain or dotted, that say what the value of an annotation is or has in it.

    They stand alone, beside ``| None``, in ``Optional`` or ``Union``, first in ``Annotated`` or in an iterator, or in
    a container, as in ``list[Session]``, or are ``sessionmaker`` and what it has in brackets. In
    ``Callable[[Engine], Session]`` they are what the function takes and gives, but only for one that gives a session.
    ``type[Session]`` has none: the value is a class. A part in quotes is yielded as its string.
    """
    match node:
        case libcst.Name() | libcst.Attribute() | libcst.SimpleString():
            yield node
        case libcst.BinaryOperation(left=left, operator=libcst.BitOr(), right=right):
            yield from type_names(left, scope, symbols)
            yield from type_names(right, scope, symbols)
        case libcst.Subscript(value=form):
            name = symbols.resolve(form, scope)
            parts = [item.slice.value for item in node.slice if isinstance(item.slice, libcst.Index)]
            if name == names.SESSIONMAKER:
                yield form
            elif name in WRAPPERS | ITEM_TYPES:
                parts = parts[:1]
            elif name in names.CALLABLES and symbols.annotated_type(node, scope) in names.MAKERS.values():
                taken = [one.value for part in parts[:1] if isinstance(part, libcst.List) for one in part.elements]
                parts = [*taken, *parts[1:]]
            elif name not in UNIONS and not is_container(name or ""):
                return
            for part in parts:
                yield from type_names(part, scope, symbols)


def all_type_names(node: libcst.BaseExpression, scope: Scope, symbols: SymbolIndex) -> Iterator[libcst.BaseExpression]:
    """Yield the same names, with those in quotes in the place of each string."""
    for name in type_names(node, scope, symbols):
        if not isinstance(name, libcst.SimpleString):
            yield name
        elif (parsed := symbols.parse(name)) is not None:
            yield from all_type_names(parsed, scope, symbols)
