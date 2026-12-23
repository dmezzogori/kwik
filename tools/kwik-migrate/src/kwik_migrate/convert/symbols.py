"""
Index of the symbols of a project: its functions, classes, imports and module-level names.

A name or a type that is not certain is absent from the tables; ``inference`` says what counts as certain.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING

import libcst
from libcst.metadata import PositionProvider

from kwik_migrate.convert.imports import ImportRoots
from kwik_migrate.convert.inference import (
    NAMES,
    SELF_TYPES,
    UNKNOWN,
    Inference,
    Parameter,
    PytestRole,
    is_accessor,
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

    from kwik_migrate.convert.calls import CallGraph
    from kwik_migrate.convert.held import Body
    from kwik_migrate.convert.manifest import Manifest
    from kwik_migrate.convert.models import Models
    from kwik_migrate.convert.scopes import Binding, ModuleScopes, RawClass, RawFunction, Scope
    from kwik_migrate.index import ProjectIndex

ROOT_CONFTEST = "conftest.py"
"""The file at the root of a project whose fixtures and plugins are for all its tests."""


@dataclass(frozen=True)
class Span:
    """A place in the original source of a module: lines from 1, columns from 0. Decorators are not included."""

    line: int
    column: int
    end_line: int
    end_column: int

    def has(self, other: Span) -> bool:
        """Tell whether ``other`` is the same place, or one inside it."""
        is_after = (self.line, self.column) <= (other.line, other.column)
        return is_after and (other.end_line, other.end_column) <= (self.end_line, self.end_column)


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

    def __init__(self, index: ProjectIndex, manifest: Manifest, *, tests_path: str) -> None:
        """Index the modules of ``index``; ``tests_path`` is that of the configuration."""
        root = (index.root or Path()).resolve()
        tests, conftest = (root / tests_path).resolve(), root / ROOT_CONFTEST
        self.test_modules = frozenset(
            info.name for info in index.iter_modules() if info.path.is_relative_to(tests) or info.path == conftest
        )
        """The modules in the path of the tests, with the conftest at the root of the project."""
        imports = ImportRoots(index.modules, tests_path)
        collected = {module.name: collect(module, imports) for module in index.iter_modules()}
        super().__init__(collected, manifest, imports)
        self.index = index
        self._tests_path = tests_path
        self._read: dict[libcst.Call, libcst.Attribute] = {}
        """The attributes that calls of ``getattr`` read."""
        self.functions: dict[str, FunctionInfo] = {}
        """The last definition of each function; one that shares its name with a class is here and in ``classes``."""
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
        self.call_graph: CallGraph | None = None
        """The calls of the project, once ``CallGraph.build`` has found them."""
        self.names_taken: Mapping[str, set[str]] | None = None
        """What other modules take from each one, once ``mentions.names_taken`` has found it."""
        self.models: Models | None = None
        """The mapped classes, once ``models.models_of`` has read them."""
        self.bodies: dict[RawFunction, Body] = {}
        """What is around the code of functions, once ``held.Held`` has read it."""

        self._fill(collected)

    @classmethod
    def build(cls, index: ProjectIndex, manifest: Manifest, *, tests_path: str) -> SymbolIndex:
        """Index the symbols of the modules of ``index``; ``tests_path`` is that of the configuration."""
        return cls(index, manifest, tests_path=tests_path)

    def functions_behind(self, expression: libcst.BaseExpression, scope: Scope) -> tuple[FunctionInfo, ...]:
        """
        Return the functions of the project a callee may lead to, also when it is not proven to be one of them.

        See ``definitions_behind``: what follows calls uses it where ``resolve`` gives no function.
        """
        return tuple(self.function_of[raw.scope] for raw in self.definitions_behind(expression, scope))

    def callee(self, func: libcst.BaseExpression, scope: Scope) -> tuple[libcst.BaseExpression, Scope]:
        """
        Return what a call runs, with the scope that evaluates it, when that is a method under another name.

        It is ``session.commit`` for a call of ``commit``, a variable with that value alone, and for one of
        ``getattr(session, "commit")``. For any other call it is ``func`` itself.
        """
        value, at = func, scope
        if isinstance(func, libcst.Name):
            _, bindings = self.bindings_of(func.value, scope) or (None, ())
            match bindings:
                case [Assigned(value=libcst.Attribute() | libcst.Call() as given, scope=evaluated)]:
                    value, at = given, evaluated
        if isinstance(value, libcst.Call):
            value = self._read_by_name(value, at) or func
        return (value, at) if isinstance(value, libcst.Attribute) else (func, scope)

    def _read_by_name(self, call: libcst.Call, scope: Scope) -> libcst.Attribute | None:
        """Return ``x.name`` for ``getattr(x, "name")``, None for any other call; it is the same node each time."""
        match call.args:
            case [libcst.Arg(value=holder, keyword=None, star=""), libcst.Arg(value=libcst.SimpleString() as name), *_]:
                attribute = name.evaluated_value
                is_name = isinstance(attribute, str) and attribute.isidentifier()
                if is_name and self.resolve(call.func, scope) == "builtins.getattr":
                    return self._read.setdefault(call, libcst.Attribute(holder, libcst.Name(str(attribute))))
        return None

    def scope_named(self, name: str, module: str, place: Span | None = None) -> Scope:
        """
        Return the scope of the function or class ``name``, or that of ``module`` when it is neither.

        Of several definitions of that name, it is the one with the code at ``place``, and the last one without it.
        """
        info = self.functions.get(name) or self.classes.get(name)
        if place is not None:
            info = next((one for one in self.redefinitions.get(name, ()) if one.span.has(place)), info)
        return self.module_scopes[module] if info is None else info.scope

    @cached_property
    def owners(self) -> dict[libcst.CSTNode, FunctionInfo | ClassInfo]:
        """Every definition of a function or class, by its node."""
        infos = (self.function_of.values(), self.classes.values(), *self.redefinitions.values())
        return {info.node: info for found in infos for info in found}

    @cached_property
    def tests(self) -> frozenset[str]:
        """The modules in the path of the tests."""
        path = None if self.index.root is None else (self.index.root / self._tests_path).resolve()
        found = self.index.modules.items() if path is not None else ()
        return frozenset(name for name, module in found if module.path.is_relative_to(path or ""))

    @cached_property
    def method_names(self) -> frozenset[str]:
        """The names of all methods of the classes of the project."""
        return frozenset(info.node.name.value for info in self.function_of.values() if info.class_name is not None)

    def span_of(self, module: str, node: libcst.CSTNode) -> Span:
        """Return where a node of an indexed module is."""
        return self._span(node, self.index.modules[module].wrapper.resolve(PositionProvider))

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
                for info in infos:  # the last one of each kind stays
                    if isinstance(info, ClassInfo):
                        self.classes[qualified] = info
                    elif info is infos[0] or not is_accessor(info.node):
                        self.functions[qualified] = info
                if len(infos) > 1:
                    self.redefinitions[qualified] = tuple(infos)

    def _fill_module(self, module: str, scope: Scope) -> None:
        table = self.module_globals[module] = {}
        for name in dict.fromkeys([*scope.bindings, *sorted(self.names_from_stars(scope))]):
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
        found = {name: self._own_attribute(raw, name) for name in sorted(set_names | raw.writes.keys())}
        types = {name: raw.name if type_ in SELF_TYPES else type_ for name, type_ in found.items()}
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
