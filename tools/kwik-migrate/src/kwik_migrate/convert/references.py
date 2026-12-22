"""
What is done with a function that is named and not called.

Once the function is a coroutine, it matters who calls it from there. That can be read when it is kept in a table that
code in sight calls it from. What a library does with it is not known here; ``contexts`` has a list.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert import names
from kwik_migrate.convert.scopes import Assigned, Derived
from kwik_migrate.convert.sites import TABLES

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from kwik_migrate.convert.calls import CallGraph
    from kwik_migrate.convert.scopes import Binding, Scope
    from kwik_migrate.convert.sites import Site
    from kwik_migrate.convert.symbols import SymbolIndex


class References:
    """Reads what the functions that are named are used for."""

    def __init__(self, symbols: SymbolIndex, graph: CallGraph) -> None:
        """Read the references of ``graph``."""
        self._symbols = symbols
        self._graph = graph
        self._variables: dict[libcst.BaseExpression, list[tuple[Scope, str]]] | None = None

    # -- kept in a table -----------------------------------------------------------------------------------------

    def places(self, table: libcst.BaseExpression) -> list[Site[libcst.Call]]:
        """Return the calls of what is in a table, through the variables or the attribute that has it."""
        holders = self._holders().get(table, [])
        return [
            site
            for site in (self._graph.code.calls if holders else ())
            if not site.is_quoted and self._is_item(site.node.func, site.scope, holders, set())
        ]

    def are_awaited(self, table: libcst.BaseExpression) -> bool:
        """
        Tell whether the code that calls what is in a table awaits it.

        That is so for each place, unless the function around it asks whether it has a coroutine function.
        """
        holders = self._holders().get(table, [])
        places = self.places(table)
        awaited = self._graph.code.awaited
        asking = {
            site.caller
            for site in self._graph.code.calls
            if self._symbols.resolve(site.node.func, site.scope) in names.ASKS_FOR_COROUTINE
            if any(self._is_item(arg.value, site.scope, holders, set()) for arg in site.node.args)
        }
        in_way = {site.caller for site in places if site.node in awaited} & asking
        return bool(places) and all(site.node in awaited or site.caller in in_way for site in places)

    def _holders(self) -> Mapping[libcst.BaseExpression, list[tuple[Scope, str]]]:
        """Return the variables of the project that have a table, by the table, each with the scope that binds it."""
        if self._variables is None:
            self._variables = {}
            symbols = self._symbols
            scopes = [*symbols.module_scopes.values(), *(info.scope for info in symbols.classes.values())]
            bound = [
                (scope, name, binding)
                for scope in (*scopes, *symbols.function_of)
                for name, bindings in scope.bindings.items()
                for binding in bindings
            ]
            bound += [
                (info.scope, name, binding)
                for cls, info in symbols.classes.items()
                for name in symbols.written_attributes(cls)
                for binding, _ in symbols.attribute_bindings(cls, name)
            ]
            for scope, name, binding in bound:
                for table in _tables_in(binding.value) if isinstance(binding, Assigned) and binding.value else ():
                    self._variables.setdefault(table, []).append((scope, name))
        return self._variables

    def _is_table(self, node: libcst.BaseExpression, scope: Scope, holders: list[tuple[Scope, str]]) -> bool:
        """Tell whether an expression is one of the variables that have the table."""
        symbols = self._symbols
        if symbols.resolve(node, scope) in {f"{at.name}.{name}" for at, name in holders if at.kind != "function"}:
            return True
        if isinstance(node, libcst.Name):
            binder, _ = symbols.possible_bindings(node.value, scope)
            return (binder, node.value) in holders
        if isinstance(node, libcst.Attribute) and (cls := symbols.type_of(node.value, scope)) is not None:
            return any(at.name in symbols.order_behind(cls) and name == node.attr.value for at, name in holders)
        return False

    def _is_item(
        self, node: libcst.BaseExpression, scope: Scope, holders: list[tuple[Scope, str]], seen: set[object]
    ) -> bool:
        """Tell whether an expression gives something out of the table."""
        if (node, scope) in seen:
            return False
        seen.add((node, scope))

        def is_item(inner: libcst.BaseExpression, at: Scope = scope) -> bool:
            return self._is_item(inner, at, holders, seen)

        def is_part(inner: libcst.BaseExpression, at: Scope = scope) -> bool:
            return self._is_table(inner, at, holders) or is_item(inner, at)

        match node:
            case libcst.Subscript(value=inner):
                return is_part(inner)
            case libcst.Attribute(value=inner):
                return is_item(inner)
            case libcst.Call(func=libcst.Attribute(value=inner, attr=libcst.Name(value=method))):
                return method in names.ITEM_METHODS and is_part(inner)
            case libcst.Name(value=name):
                _, bindings = self._symbols.possible_bindings(name, scope)
                return any(_gives(binding, is_item, is_part) for binding in bindings)
        return False


def _gives(
    binding: Binding,
    is_item: Callable[[libcst.BaseExpression, Scope], bool],
    is_part: Callable[[libcst.BaseExpression, Scope], bool],
) -> bool:
    """Tell whether a binding gives a name something out of a table, or out of a part of one."""
    match binding:
        case Assigned(value=value, scope=scope) if value is not None:
            return is_item(value, scope)
        case Derived(source=source, scope=scope):
            inner = source
            if isinstance(source, libcst.Call) and isinstance(source.func, libcst.Attribute) and not source.args:
                inner = source.func.value  # ``table.items()``
            return is_part(inner, scope)
    return False


def _tables_in(node: libcst.CSTNode) -> list[libcst.BaseExpression]:
    tables = _Tables()
    node.visit(tables)
    return tables.found


class _Tables(libcst.CSTVisitor):
    """Collects the outermost containers that are written out in an expression."""

    def __init__(self) -> None:
        super().__init__()
        self.found: list[libcst.BaseExpression] = []

    def on_visit(self, node: libcst.CSTNode) -> bool:
        if isinstance(node, TABLES):
            self.found.append(node)  # type: ignore[arg-type]
            return False
        return True
