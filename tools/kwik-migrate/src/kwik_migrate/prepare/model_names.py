"""
The models in the files that ``prepare query`` gets, by the names that queries have for them.

``ISBN`` may be a model or a constant with a table, and ``Models`` a model or an enum of models, whose members give
models where the attributes of a model give columns. The class tells: SQLAlchemy maps it through a base, a metaclass or
a decorator that is not of Python. A plain class is not known to be a model, since ``map_imperatively`` may map it
anywhere; what it assigns itself is no column in any case. A module is read when a query names something in it, and the
others are not.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, cast

import libcst
import libcst.matchers as m
from libcst.helpers import get_absolute_module_from_package_for_import, get_full_name_for_node
from libcst.metadata import BuiltinAssignment, MetadataWrapper, ScopeProvider

from kwik_migrate.index import module_name, module_names, src_is_package

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Iterator, Mapping
    from pathlib import Path

    from libcst.metadata import BaseAssignment, Scope

ENUM = "enum."
MAPS_NOTHING = sys.stdlib_module_names | {"pydantic", "pydantic_settings", "typing_extensions"}
"""The packages whose classes and decorators make no model."""
ALIASED = m.Name("aliased") | m.Attribute(attr=m.Name("aliased"))
CONSTANT = m.Name("None") | m.Name("True") | m.Name("False")


@dataclass(frozen=True, eq=False)
class _Module:
    """A module that was read: its names, its star imports, and the values that it gives to single names."""

    path: Path
    scope: Scope
    stars: list[libcst.ImportFrom]
    values: Mapping[libcst.CSTNode, libcst.BaseExpression]


_Definition = tuple[libcst.ClassDef, _Module] | Literal["other", "unknown"]
"""What a name stands for: a class with its module, something else, or what the files do not define."""


class ModelNames:
    """Tells which dotted names are models."""

    def __init__(self, files: Collection[Path] = (), *, root: Path | None = None) -> None:
        """Note the module of each file; a name that two files have says nothing."""
        root = None if root is None else root.resolve()
        self._names = {} if root is None else module_names(files, root, is_from_root=src_is_package(root))
        self._files: dict[str, Path | None] = {}
        for path in files:
            name = self._module_of(path)
            self._files[name] = None if name in self._files else path
        self._read: dict[str, _Module | None] = {}

    def _module_of(self, path: Path) -> str:
        return self._names.get(path) or module_name(path, path.parent)

    def imported(self, assignment: BaseAssignment, path: Path) -> str | None:
        """Return the dotted name of what an import in the file ``path`` binds, None for anything else."""
        node = getattr(assignment, "node", None)
        if not isinstance(node, libcst.Import | libcst.ImportFrom) or isinstance(node.names, libcst.ImportStar):
            return None
        for alias in node.names:
            name, bound = alias.evaluated_name, alias.evaluated_alias
            if isinstance(node, libcst.Import) and bound is None:
                name = name.partition(".")[0]
            if (bound or name) == assignment.name:
                source = "" if isinstance(node, libcst.Import) else self._source_of(node, path)
                return None if source is None else f"{source}.{name}".removeprefix(".")
        return None

    def _source_of(self, node: libcst.ImportFrom, path: Path) -> str | None:
        """Return the module that a ``from`` import takes its names from."""
        module = self._module_of(path)
        package = module if path.name == "__init__.py" else module.rpartition(".")[0]
        return get_absolute_module_from_package_for_import(package, node)

    def dotted(self, expression: libcst.BaseExpression, scope: Scope, path: Path) -> list[str]:
        """Return the dotted names that an expression in the file ``path`` may have, by the imports it starts from."""
        leading, dot, rest = (get_full_name_for_node(expression) or "").partition(".")
        assignments = [*scope[leading]]
        is_builtin = any(isinstance(one, BuiltinAssignment) for one in assignments)
        own = f"{'builtins' if is_builtin else self._module_of(path)}.{leading}"
        return sorted(
            f"{name}{dot}{rest}" for name in {self.imported(one, path) or own for one in assignments} or {own}
        )

    def is_model(self, names: Iterable[str]) -> bool | None:
        """Tell whether dotted names, those of one expression, lead to a model; None when the files do not show it."""
        answers = [
            self._is_mapped(*one) if isinstance(one, tuple) else {"other": False}.get(one)
            for name in names
            for one in self._definitions(name)
        ]
        return False if False in answers else None if None in answers else True

    def is_constant(self, names: Iterable[str]) -> bool:
        """Tell whether one of some dotted names is what a class that is not known to be a model assigns itself."""
        for cls, _, own in (name.rpartition(".") for name in names):
            found = [one for one in self._definitions(cls) if isinstance(one, tuple) and not self._is_mapped(*one)]
            if any(own in _assigned_in(node) for one in found for node in self._lineage(*one)[0]):
                return True
        return False

    def _definitions(self, name: str, inside: frozenset[str] = frozenset()) -> list[_Definition]:
        """Return what a dotted name stands for, also through imports, other names and ``aliased(...)``."""
        module, _, own = name.rpartition(".")
        if not module or name in inside:
            return ["unknown"]
        inside |= {name}
        unread: _Definition = "unknown" if self._module(name) is None else "other"  # a module is no class
        if self._module(module) is None:
            # What a class or an object has is no class that is known.
            return [unread if one == "unknown" else "other" for one in self._definitions(module, inside)]
        found = list[_Definition]()
        for read in self._binding(module, own):
            for assignment in read.scope.assignments[own]:
                node = cast("libcst.CSTNode", getattr(assignment, "node", None))
                if isinstance(node, libcst.ClassDef):
                    found.append((node, read))
                elif isinstance(node, libcst.Import | libcst.ImportFrom):
                    found += self._definitions(self.imported(assignment, read.path) or "", inside)
                elif node in read.values:
                    names = self.dotted(read.values[node], read.scope, read.path)
                    found += [one for other in names for one in self._definitions(other, inside)]
                else:
                    found.append("other")
        return found or [unread]

    def _binding(self, module: str, own: str) -> Iterator[_Module]:
        """Yield the modules that give a name its value: the one itself, or else those of its star imports."""
        pending = [module]
        for name in pending:  # it grows
            read = self._module(name)
            if read is not None and read.scope.assignments[own]:
                yield read
            elif read is not None:
                sources = [self._source_of(star, read.path) for star in read.stars]
                pending += [source for source in sources if source is not None and source not in pending]

    def _is_mapped(self, node: libcst.ClassDef, module: _Module) -> bool | None:
        """Tell whether a class is a model: never an enum, and None for one that nothing maps where it is."""
        _, others = self._lineage(node, module)
        if any(one.startswith(ENUM) for one in others):
            return False
        return any(one.partition(".")[0] not in MAPS_NOTHING for one in others) or None

    def _lineage(self, node: libcst.ClassDef, module: _Module) -> tuple[list[libcst.ClassDef], set[str]]:
        """Return a class with its bases in the files, and the names of the other bases, metaclasses and decorators."""
        classes, others = [(node, module)], set[str]()
        for cls, at in classes:  # it grows
            makers = [base.value for base in cls.bases] + [one.decorator for one in cls.decorators]
            makers += [one.value for one in cls.keywords if one.keyword and one.keyword.value == "metaclass"]
            for name in (name for maker in makers for name in self.dotted(maker, at.scope, at.path)):
                for one in self._definitions(name):
                    if isinstance(one, str):
                        others.add(name)
                    elif one not in classes:
                        classes.append(one)
        return [cls for cls, _ in classes], others

    def _module(self, name: str) -> _Module | None:
        """Return a module of the run, None when there is no file that can be read."""
        if name not in self._read:
            path, self._read[name] = self._files.get(name), None
            if path is not None:
                try:
                    wrapper = MetadataWrapper(libcst.parse_module(path.read_bytes()))
                except (libcst.ParserSyntaxError, OSError, UnicodeDecodeError, LookupError, SyntaxError):
                    return None  # the run reports it
                lines = [line for line in wrapper.module.body if isinstance(line, libcst.SimpleStatementLine)]
                imports = [part for line in lines for part in line.body if isinstance(part, libcst.ImportFrom)]
                scope = wrapper.resolve(ScopeProvider)[wrapper.module]
                stars = [one for one in imports if isinstance(one.names, libcst.ImportStar)]
                if scope is not None:
                    self._read[name] = _Module(path, scope, stars, dict(_values_in(wrapper.module)))
        return self._read[name]


def _values_in(module: libcst.Module) -> Iterator[tuple[libcst.CSTNode, libcst.BaseExpression]]:
    """Yield the names that a module assigns another name to, or ``aliased(...)`` of one, each with that."""
    for node in m.findall(module, m.Assign() | m.AnnAssign()):
        value = cast("libcst.Assign | libcst.AnnAssign", node).value
        if isinstance(value, libcst.Call) and value.args and m.matches(value.func, ALIASED):
            value = value.args[0].value
        if isinstance(value, libcst.Name | libcst.Attribute):
            targets = [node.target] if isinstance(node, libcst.AnnAssign) else [one.target for one in node.targets]
            yield from ((target, value) for target in targets)


def _assigned_in(node: libcst.ClassDef) -> set[str]:
    """
    Return the names that a class assigns itself, and those of the classes in it.

    A field with a default (``title: str = ""``) is none, but for what has another name: ``BOOK: ClassVar = Book``.
    """
    found = set[str]()
    for line in node.body.body:
        for part in line.body if isinstance(line, libcst.SimpleStatementLine) else [line]:
            match part:
                case libcst.ClassDef(name=name):
                    found.add(name.value)
                case libcst.Assign(targets=targets):
                    found |= {one.target.value for one in targets if isinstance(one.target, libcst.Name)}
                case libcst.AnnAssign(target=libcst.Name(value=own), value=libcst.Name() | libcst.Attribute() as value):
                    found |= set() if m.matches(value, CONSTANT) else {own}
    return found
