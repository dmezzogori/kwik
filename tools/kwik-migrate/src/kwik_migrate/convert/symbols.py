"""
Index of the symbols of a project: its functions, classes, imports and module-level names.

A name or a type that is not certain is absent from the tables; ``inference`` says what counts as certain.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import libcst
from libcst.metadata import PositionProvider

from kwik_migrate.convert.inference import (
    NAMES,
    UNKNOWN,
    Inference,
    Parameter,
    PytestRole,
    is_annotated,
    is_none,
    is_unknown,
    without_subscript,
)
from kwik_migrate.convert.origins import Origins
from kwik_migrate.convert.scopes import Assigned, Defined, collect
from kwik_migrate.convert.solver import NOTHING, join

if TYPE_CHECKING:
    from collections.abc import Mapping

    from kwik_migrate.convert.manifest import Manifest
    from kwik_migrate.convert.scopes import Binding, ModuleScopes, RawClass, RawFunction, Scope
    from kwik_migrate.index import ProjectIndex


@dataclass(frozen=True)
class Span:
    """A place in the original source of a module: lines from 1, columns from 0. Decorators are not included."""

    line: int
    column: int
    end_line: int
    end_column: int


@dataclass(frozen=True, eq=False)
class FunctionInfo:
    """A function or method of the project; ``node`` belongs to the module of the index's own wrapper."""

    name: str
    module: str
    span: Span
    class_name: str | None
    decorators: tuple[str, ...]
    """The names ``resolve`` gives, without the arguments of a call; ``UNKNOWN`` for one it cannot name."""
    is_async: bool
    is_generator: bool
    parameters: tuple[Parameter, ...]
    local_types: dict[str, str]
    """The types of the parameters and local variables that are known."""
    pytest_role: PytestRole | None
    scope: Scope = field(repr=False)
    node: libcst.FunctionDef = field(repr=False)


@dataclass(frozen=True, eq=False)
class ClassInfo:
    """A class of the project; ``bases`` has ``UNKNOWN`` in the place of a base that cannot be named."""

    name: str
    module: str
    span: Span
    decorators: tuple[str, ...]
    bases: list[str]
    annotations: dict[str, str]
    """The types of the attributes annotated in the class body."""
    attributes: dict[str, str]
    """The types of the other attributes, assigned in the class body or to ``self`` in a method."""
    unknown_attributes: frozenset[str]
    """The attributes the class sets whose type is unknown: they hide those of its bases."""
    scope: Scope = field(repr=False)
    node: libcst.ClassDef = field(repr=False)


class SymbolIndex(Inference):
    """
    The symbols of a project.

    The tables hold what is known of every definition. ``lookup``, ``resolve`` and ``type_of`` answer for any
    expression, given the scope that evaluates it: ``module_scopes[module]``, or the ``scope`` of a function or class.
    """

    def __init__(self, index: ProjectIndex, manifest: Manifest) -> None:
        """Index the modules of ``index``."""
        collected = {module.name: collect(module) for module in index.iter_modules()}
        super().__init__(collected, manifest)
        self.index = index
        self.functions: dict[str, FunctionInfo] = {}
        self.classes: dict[str, ClassInfo] = {}
        self.redefinitions: dict[str, tuple[FunctionInfo | ClassInfo, ...]] = {}
        """Every definition, in source order, of each function or class defined more than once."""
        self.module_globals: dict[str, dict[str, str]] = {}
        """What each module-level name stands for; a variable is ``<module>.<name>``."""
        self.instance_types: dict[str, str] = {}
        """The class of each module-level variable whose value is known to be an instance."""
        self.results_of: dict[str, str] = {}
        """The callee of each module-level variable assigned from a call, known to be a class or not."""
        self.function_of: dict[Scope, FunctionInfo] = {}
        """The function of each function scope: every definition, also of a name defined more than once."""
        self.origins = Origins(self)

        self._fill(collected)

    @classmethod
    def build(cls, index: ProjectIndex, manifest: Manifest) -> SymbolIndex:
        """Index the symbols of the modules of ``index``."""
        return cls(index, manifest)

    # -- the tables --------------------------------------------------------------------------------------------

    def _fill(self, collected: Mapping[str, ModuleScopes]) -> None:
        for name, module in collected.items():
            self._fill_module(name, module.scope)
            positions = self.index.modules[name].wrapper.resolve(PositionProvider)
            found: dict[str, list[FunctionInfo | ClassInfo]] = {}
            for function in module.functions:
                info = self.function_of[function.scope] = self._function(function, positions)
                found.setdefault(function.name, []).append(info)
            for cls in module.classes:
                found.setdefault(cls.name, []).append(self._class(cls, positions))
            for qualified, infos in found.items():
                last = infos[0] if self._is_accessor(infos[-1]) else infos[-1]
                if isinstance(last, FunctionInfo):
                    self.functions[qualified] = last
                else:
                    self.classes[qualified] = last
                if len(infos) > 1:
                    self.redefinitions[qualified] = tuple(infos)

    def _fill_module(self, module: str, scope: Scope) -> None:
        table = self.module_globals[module] = {}
        for name in dict.fromkeys([*scope.bindings, *sorted(self._names_from_stars(scope))]):
            target = self._definition(scope, name)
            if not target:
                continue
            table[name] = target
            if self._variable(target) != (scope, name):
                continue
            if type_ := self._type_in(scope, name):
                self.instance_types[target] = type_
            if callee := join(map(self._callee, scope.bindings[name])):
                self.results_of[target] = callee

    def _callee(self, binding: Binding) -> str | None:
        """Return what a binding calls to get its value, ``NOTHING`` when it gives none."""
        if not isinstance(binding, Assigned):
            return None
        if binding.value is None or is_none(binding.value):
            return NOTHING
        if not isinstance(binding.value, libcst.Call):
            return None
        return self.resolve(without_subscript(binding.value.func), binding.scope)

    @staticmethod
    def _is_accessor(info: FunctionInfo | ClassInfo) -> bool:
        """Tell whether a definition is the setter or deleter of the property of its name."""
        decorators = info.node.decorators
        return any(
            isinstance(d.decorator, libcst.Attribute)
            and isinstance(d.decorator.value, libcst.Name)
            and d.decorator.value.value == info.node.name.value
            and d.decorator.attr.value in {"setter", "deleter", "getter"}
            for d in decorators
        )

    @staticmethod
    def _span(node: libcst.CSTNode, positions: Mapping[libcst.CSTNode, object]) -> Span:
        code = positions[node]
        return Span(code.start.line, code.start.column, code.end.line, code.end.column)  # type: ignore[attr-defined]

    def _function(self, raw: RawFunction, positions: Mapping[libcst.CSTNode, object]) -> FunctionInfo:
        known = {name: self._type_of_name(name, raw.scope) for name in raw.scope.bindings}
        return FunctionInfo(
            name=raw.name,
            module=raw.scope.module,
            span=self._span(raw.node, positions),
            class_name=raw.enclosing.name if raw.enclosing.kind == "class" else None,
            decorators=self._decorators(raw),
            is_async=raw.node.asynchronous is not None,
            is_generator=raw.is_generator,
            parameters=self._parameters(raw),
            local_types={name: type_ for name, type_ in known.items() if type_},
            pytest_role=self._pytest_role(raw),
            scope=raw.scope,
            node=raw.node,
        )

    def _class(self, raw: RawClass, positions: Mapping[libcst.CSTNode, object]) -> ClassInfo:
        annotated = [name for name, bindings in raw.scope.bindings.items() if any(map(is_annotated, bindings))]
        set_names = {
            name for name, bindings in raw.scope.bindings.items() if not any(isinstance(b, Defined) for b in bindings)
        }
        types = {name: self._own_attribute(raw, name) for name in sorted(set_names | raw.writes.keys())}
        return ClassInfo(
            name=raw.name,
            module=raw.scope.module,
            span=self._span(raw.node, positions),
            decorators=self._decorators(raw),
            bases=[UNKNOWN if is_unknown(base) else base for base in self._at(NAMES, lambda: self._class_bases(raw))],
            annotations={name: type_ for name in annotated if (type_ := types.get(name))},
            attributes={name: type_ for name, type_ in types.items() if type_ and name not in annotated},
            unknown_attributes=frozenset(name for name, type_ in types.items() if not type_),
            scope=raw.scope,
            node=raw.node,
        )
