"""
What a star import of a library may hide: a name that is imported or defined above it, and all that is made with it.

Such an import has an entry (``CV011``), which says how to move it. Until that is done, nothing that is written where
the name is used shows more, so no other entry is about something that is behind it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert.scopes import Assigned, Entered, Imported, Received
from kwik_migrate.convert.type_names import all_type_names

if TYPE_CHECKING:
    from collections.abc import Iterator

    from kwik_migrate.convert.scopes import Binding, Scope
    from kwik_migrate.convert.symbols import SymbolIndex

    Placed = tuple[libcst.BaseExpression, Scope]


class HiddenNames:
    """Tells what stands for a name that a star import may hide."""

    def __init__(self, symbols: SymbolIndex) -> None:
        """Find these names in the modules of a project."""
        self._symbols = symbols
        self._names = {
            (module, name) for star in symbols.hiding_stars() for module, hidden in star.hidden for name in hidden
        }

    def is_behind(self, node: libcst.CSTNode, scope: Scope) -> bool:
        """
        Tell whether an expression starts with such a name, or with a variable that has its value or class from one.

        That goes through annotations, aliases, ``with`` and the modules of the project that import from each other.
        """
        if not self._names or not isinstance(node, libcst.BaseExpression):
            return False
        pending, seen = [(node, scope)], set()
        for one, at in pending:  # it grows
            name = root_of(one)
            if not isinstance(name, libcst.Name):
                continue
            binder, bindings = self._symbols.possible_bindings(name.value, at)
            if binder is None or (binder, name.value) in seen:
                continue
            if (binder.name, name.value) in self._names:
                return True
            seen.add((binder, name.value))
            pending += [said for binding in bindings for said in self._said_by(binding)]
        return False

    def _said_by(self, binding: Binding) -> Iterator[Placed]:
        """Yield what a binding has its value from, or the names that say its class."""
        annotation, scope = None, None
        match binding:
            case Imported(path=path, name=name) if path in self._symbols.module_scopes and name is not None:
                yield libcst.Name(name), self._symbols.module_scopes[path]
            case Received(function=function, position=position):
                annotated = function.parameters[position][1].annotation
                annotation, scope = annotated and annotated.annotation, function.outer
            case Assigned(annotation=annotation, scope=scope, value=value) if value is not None:
                yield value, scope
                annotation = annotation or value  # the value of an alias has the same form
            case Assigned(annotation=annotation, scope=scope):
                pass
            case Entered(context=context, scope=scope):
                yield context, scope
        if annotation is not None and scope is not None:
            yield from ((name, scope) for name in all_type_names(annotation, scope, self._symbols))


def root_of(node: libcst.BaseExpression) -> libcst.BaseExpression:
    """Return what an expression starts with, such as ``x`` in ``x.y[0].z()``."""
    while isinstance(node, libcst.Attribute | libcst.Subscript | libcst.Call):
        node = node.func if isinstance(node, libcst.Call) else node.value
    return node
