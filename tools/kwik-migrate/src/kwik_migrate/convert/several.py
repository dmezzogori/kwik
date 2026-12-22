"""
The classes that an object may be of, where code in sight gives it objects of more than one.

A type is what the first class of an object says of an attribute, or nothing for a union. Here each assignment counts:
also those of the classes that derive from it, and of code that sets the attribute of an object, as ``a.repo = Repo()``.
What the tests put there says nothing of the application. Values whose class is not known are left out.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert.inference import UNIONS, WRAPPERS, is_none, without_subscript
from kwik_migrate.convert.scopes import Assigned, Derived, Received

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from kwik_migrate.convert.scopes import Binding, Scope
    from kwik_migrate.convert.sites import Code
    from kwik_migrate.convert.symbols import SymbolIndex


class SeveralClasses:
    """Finds the calls of methods that run another one for each class of their object."""

    def __init__(self, symbols: SymbolIndex, code: Code) -> None:
        """Read the assignments in the ``code`` of a project."""
        self._symbols = symbols
        self._code = code
        self._stored: dict[str, list[tuple[libcst.BaseExpression, Assigned]]] = {}
        """The assignments to an attribute of an object, by the name of the attribute."""
        for target, value in code.stored:
            if isinstance(target, libcst.Attribute):
                found = self._stored.setdefault(target.attr.value, [])
                found.append((target.value, Assigned(value.node, value.scope)))

    def methods(self, func: libcst.BaseExpression, scope: Scope) -> tuple[str, ...]:
        """
        Return the methods that a call of ``func`` may run, when they are several that do not override each other.

        Those that do are converted together, and one of them stands for all.
        """
        if not isinstance(func, libcst.Attribute):
            return ()
        symbols, name = self._symbols, func.attr.value
        found: dict[str, set[str]] = {}
        for cls in sorted(self.classes(func.value, scope)):
            method = symbols.find_method(cls, name)
            if method not in symbols.functions:
                continue
            family = {f"{one}.{name}" for one in symbols.order_behind(cls) if f"{one}.{name}" in symbols.functions}
            if all(family.isdisjoint(other) for other in found.values()):
                found[method or ""] = family
        return tuple(found) if len(found) > 1 else ()

    def classes(self, node: libcst.BaseExpression, scope: Scope) -> set[str]:
        """Return the classes of the project that an object is known to be of in some place."""
        match node:
            case (
                libcst.Subscript(value=table)
                | libcst.Call(func=libcst.Attribute(value=table, attr=libcst.Name(value="get" | "pop")))
            ):
                return self._items(table, scope)
            case libcst.Name() if not self._code.is_bound(node) or node in self._code.loops:
                loop = self._code.loops.get(node)
                _, bindings = self._symbols.possible_bindings(node.value, scope)
                looped = [one for one in bindings if isinstance(one, Derived) and one.source is loop]
                return self._given_by(looped or bindings)
            case libcst.Attribute():
                return self._given_by(self._of_attribute(node, scope))
            case libcst.Call(func=libcst.Attribute() as func):
                given = [one for one in self._of_attribute(func, scope) if isinstance(one, Assigned)]
                values = [(one.value, one.scope) for one in given if one.value is not None]
                return {cls for value in values for cls in self._symbols.classes_named(*value)}
        return set()

    def _of_attribute(self, node: libcst.Attribute, scope: Scope) -> Iterator[Binding]:
        """Yield the assignments to an attribute of an object whose class is known, in all classes it may be of."""
        symbols, name = self._symbols, node.attr.value
        cls = symbols.type_of(node.value, scope)
        if cls is None or cls not in symbols.classes:
            return
        ignored = frozenset() if scope.module in symbols.tests else symbols.tests
        family = [one for one in symbols.family(cls) if symbols.classes[one].module not in ignored]
        for one in family:
            yield from (binding for binding, _ in symbols.attribute_bindings(one, name))
        for holder, binding in self._stored.get(name, ()):
            if binding.scope.module not in ignored and symbols.type_of(holder, binding.scope) in family:
                yield binding

    def _given_by(self, bindings: Iterable[Binding]) -> set[str]:
        """Return the classes of what some bindings give, by their annotations or else by their values."""
        found: set[str | None] = set()
        for binding in bindings:
            match binding:
                case Received(function=function, position=position):
                    annotation = function.parameters[position][1].annotation
                    if annotation is not None:
                        found |= self._members(annotation.annotation, function.outer)
                case Assigned(annotation=annotation, scope=scope) if annotation is not None:
                    found |= self._members(annotation, scope)
                case Assigned(value=libcst.Name() as value, scope=scope) if value.value in scope.bindings:
                    found |= self._given_by(one for one in scope.bindings[value.value] if isinstance(one, Received))
                case Assigned(value=libcst.Subscript() | libcst.Call() as value, scope=scope):
                    found |= {self._symbols.type_of(value, scope), *self.classes(value, scope)}
                case Assigned(value=value, scope=scope) if value is not None:
                    found.add(self._symbols.type_of(value, scope))
                case Derived(source=source, scope=scope):
                    found |= self._items(source, scope)
        return {cls for cls in found if cls is not None and cls in self._symbols.classes}

    def _items(self, source: libcst.BaseExpression, scope: Scope) -> set[str]:
        """Return the classes of the items of a container, or of its ``values()``, by the annotation of its variable."""
        if isinstance(source, libcst.Call) and isinstance(source.func, libcst.Attribute):
            source = source.func.value if source.func.attr.value == "values" else source
        bindings: Iterable[Binding] = ()
        if isinstance(source, libcst.Name):
            _, bindings = self._symbols.possible_bindings(source.value, scope)
        elif isinstance(source, libcst.Attribute):
            bindings = self._of_attribute(source, scope)
        found: set[str | None] = set()
        for binding in bindings:
            match binding:
                case Received(function=function, position=position):
                    annotated = function.parameters[position][1].annotation
                    annotation, at = None if annotated is None else annotated.annotation, function.outer
                case Assigned(annotation=annotation, scope=at):
                    pass
                case _:
                    continue
            items = [] if annotation is None else self._symbols.annotated_items(annotation, at)[0]
            found = found.union(*(self._members(*item) for item in items))
        return {cls for cls in found if cls is not None and cls in self._symbols.classes}

    def _members(self, annotation: libcst.BaseExpression, scope: Scope) -> set[str | None]:
        """Return the classes in a union, also in quotes, or the one that an annotation names."""
        symbols = self._symbols
        match annotation:
            case libcst.SimpleString():
                parsed = symbols.parse(annotation)
                return set() if parsed is None else self._members(parsed, scope)
            case libcst.BinaryOperation(left=left, operator=libcst.BitOr(), right=right):
                return self._members(left, scope) | self._members(right, scope)
            case libcst.Subscript(value=form, slice=parts):
                name = symbols.resolve(form, scope) or ""
                if name in UNIONS or name in WRAPPERS:
                    inner = [part.slice.value for part in parts if isinstance(part.slice, libcst.Index)]
                    members = (self._members(one, scope) for one in inner[: None if name in UNIONS else 1])
                    return set().union(*members)
        return set() if is_none(annotation) else {symbols.annotated_type(without_subscript(annotation), scope)}
