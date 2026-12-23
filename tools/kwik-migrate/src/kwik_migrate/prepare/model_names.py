"""
The models in the files that ``prepare query`` gets, for names that do not show by themselves that they are classes.

``ISBN`` may be a model or a constant with a table. It is a model when the module that defines it has a class of that
name with a base. A module is read when a query names something in it, and the others are not.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import libcst
from libcst.helpers import get_absolute_module_from_package_for_import
from libcst.metadata import MetadataWrapper, ScopeProvider

from kwik_migrate.index import module_name

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

    from libcst.metadata import BaseAssignment, Scope


class ModelNames:
    """Tells which dotted names are models."""

    def __init__(self, files: Iterable[Path] = (), *, root: Path | None = None) -> None:
        """Note the module of each file; a name that two files have says nothing."""
        self._root = None if root is None else root.resolve()
        self._files: dict[str, Path | None] = {}
        for path in files:
            name = self._module_of(path)
            self._files[name] = None if name in self._files else path
        self._read: dict[str, tuple[Scope, list[libcst.ImportFrom]] | None] = {}

    def _module_of(self, path: Path) -> str:
        return module_name(path, self._root or path.parent)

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

    def is_model(self, name: str, inside: frozenset[str] = frozenset()) -> bool:
        """Tell whether a dotted name leads to a class with a base, where it is or where it is imported from."""
        module, _, own = name.rpartition(".")
        path, read = self._files.get(module), self._names_in(module)
        if path is None or read is None or name in inside:
            return False
        scope, stars = read
        around, found = inside | {name}, list(scope.assignments[own])
        if not found:
            return any(self.is_model(f"{self._source_of(star, path)}.{own}", around) for star in stars)
        for one in found:
            node, source = getattr(one, "node", None), self.imported(one, path)
            is_class = isinstance(node, libcst.ClassDef) and bool(node.bases)
            if not is_class and (source is None or not self.is_model(source, around)):
                return False
        return True

    def _names_in(self, module: str) -> tuple[Scope, list[libcst.ImportFrom]] | None:
        """Return the scope of a module and its star imports, None when there is no file that can be read."""
        if module not in self._read:
            path, self._read[module] = self._files.get(module), None
            if path is not None:
                try:
                    wrapper = MetadataWrapper(libcst.parse_module(path.read_bytes()))
                except (libcst.ParserSyntaxError, OSError, UnicodeDecodeError, LookupError, SyntaxError):
                    return None  # the run reports it
                lines = [line for line in wrapper.module.body if isinstance(line, libcst.SimpleStatementLine)]
                imports = [part for line in lines for part in line.body if isinstance(part, libcst.ImportFrom)]
                scope = wrapper.resolve(ScopeProvider)[wrapper.module]
                stars = [one for one in imports if isinstance(one.names, libcst.ImportStar)]
                self._read[module] = None if scope is None else (scope, stars)
        return self._read[module]
