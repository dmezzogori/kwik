"""Whether a new import at the top of a module would close a circle of imports."""

from __future__ import annotations

from typing import TYPE_CHECKING

import libcst
from libcst.helpers import get_absolute_module_from_package_for_import, get_full_name_for_node

if TYPE_CHECKING:
    from collections.abc import Collection, Iterator, Mapping

    from kwik_migrate.index import ModuleInfo


def closes_circle(importer: str, imported: str, modules: Mapping[str, ModuleInfo]) -> bool:
    """
    Tell whether loading ``imported`` loads the module ``importer``, directly or through others.

    Only what runs when a module is loaded counts. The packages around ``importer`` have been started before it, so
    that they are the packages of another module as well is no reason to load them.
    """
    started = {importer, *_packages_of(importer)}
    pending, seen = [imported], set()
    while pending:
        name = pending.pop()
        if name == importer:
            return True
        if name not in seen and name in modules:
            seen.add(name)
            loaded = _Loaded(modules[name], modules)
            modules[name].wrapper.module.visit(loaded)
            pending += loaded.found
            pending += [
                package for one in (name, *loaded.found) for package in _packages_of(one) if package not in started
            ]
    return False


def _packages_of(module: str) -> Iterator[str]:
    while module := module.rpartition(".")[0]:
        yield module


class _Loaded(libcst.CSTVisitor):
    """Finds the modules that the import statements of a module name, without those in functions or for typing."""

    def __init__(self, module: ModuleInfo, modules: Collection[str]) -> None:
        super().__init__()
        self.found: list[str] = []
        self._modules = modules
        is_package = module.path.name == "__init__.py"
        self._package = module.name if is_package else module.name.rpartition(".")[0]

    def visit_FunctionDef(self, node: libcst.FunctionDef) -> bool:  # noqa: ARG002
        return False

    def visit_If(self, node: libcst.If) -> bool:
        is_typing = (get_full_name_for_node(node.test) or "").rpartition(".")[2] == "TYPE_CHECKING"
        if is_typing and node.orelse is not None:
            node.orelse.visit(self)
        return not is_typing

    def visit_Import(self, node: libcst.Import) -> None:
        self.found += [alias.evaluated_name for alias in node.names]

    def visit_ImportFrom(self, node: libcst.ImportFrom) -> None:
        path = get_absolute_module_from_package_for_import(self._package, node) or ""
        names = [] if isinstance(node.names, libcst.ImportStar) else [alias.evaluated_name for alias in node.names]
        inner = [f"{path}.{name}" for name in names]
        self.found += [name for name in inner if name in self._modules]
        # ``from package import module`` loads the module, whether or not the package has been loaded whole.
        if not inner or any(name not in self._modules for name in inner):
            self.found.append(path)
