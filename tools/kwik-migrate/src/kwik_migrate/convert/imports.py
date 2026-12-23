"""
Where the imports of a project lead that do not have the name of the index.

Those are the bare ones of a test, since pytest puts the directory of each test and conftest on the path, and those of
what is in ``src`` in a project that imports it both as ``app`` and as ``src.app``.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from kwik_migrate.index import SRC_DIR, gives

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Iterator

    from kwik_migrate.index import ProjectIndex

CONFTEST = "conftest"


def is_test_module(module: str, *, or_conftest: bool = False) -> bool:
    """Tell whether pytest collects a module by its name, or loads it as a conftest."""
    last = module.rpartition(".")[2]
    return last.startswith("test_") or last.endswith("_test") or (or_conftest and last == CONFTEST)


class ImportRoots:
    """
    The directories, by their dotted names, that pytest puts on the path in its default import mode, and ``src``.

    For a test or conftest, that is the first directory upwards that is no package. ``from base import X`` then means
    the file ``base.py`` in it, which the index knows by its place below the root of the project. Only the directories
    in the path of the tests count: a module elsewhere may have the name of a test without being one.
    """

    def __init__(self, index: ProjectIndex, test_modules: Collection[str]) -> None:
        """Find the directories for the modules in the path of the tests; a package is there under its own name."""
        self._modules = index.modules
        self._names = {name.partition(".")[0] for name in index.modules}
        self._sources = ((index.root or Path()) / SRC_DIR).resolve()
        beside = {name for name, module in index.modules.items() if module.path.parent == self._sources}
        self._known = (self._names - beside) | sys.stdlib_module_names
        """What a test does not find in its own directory; a file of ``src`` itself comes after one there."""
        below = {name.split(".")[1] for name in index.modules if name.startswith(f"{SRC_DIR}.")}
        self._in_src = below - self._names if index.src_is_package else set[str]()
        """What only has a name that begins with ``src``, though code may import it without that."""
        self._own = {self._root_of(name) for name in test_modules if is_test_module(name, or_conftest=True)} - {""}
        self._with_conftest = {self._root_of(name) for name in test_modules if name.rpartition(".")[2] == CONFTEST}

    def _root_of(self, module: str) -> str:
        directory = module.rpartition(".")[0]
        while directory in self._modules:
            directory = directory.rpartition(".")[0]
        return directory

    def _visible_from(self, module: str) -> Iterator[str]:
        """Yield the directories on the path whenever a module is imported, the nearest first."""
        nearest = directory = self._root_of(module)
        while directory:
            if directory in self._own and (directory == nearest or directory in self._with_conftest):
                yield directory
            directory = directory.rpartition(".")[0]

    def full_name(self, module: str, path: str, names: Iterable[str] = ()) -> str:
        """
        Return the name in the index of ``path`` in an import of ``module``; mostly it is that.

        ``names`` are those that ``from path import ...`` takes from it. A directory without a module of that name is
        not enough: Python prefers an installed package to it. The standard library is never hidden.
        """
        top, _, rest = path.partition(".")
        if top not in self._known:
            for directory in self._visible_from(module):
                found = f"{directory}.{path}"
                if found in self._modules or any(f"{found}.{name}" in self._modules for name in names):
                    return found
            if not rest and top in self._in_src and gives(self._sources, top, names):
                return f"{SRC_DIR}.{path}"
        return self.own_name(path)

    def own_name(self, path: str, *, is_setting: bool = False) -> str:
        """
        Return the name in the index for one that is written in the other form; any other one stays.

        ``src.app.load`` is ``app.load``, or the other way round, as ``src_is_package`` finds it. What a setting names
        is never of a library.
        """
        top, name, *_ = [*re.split("[.:]", path, maxsplit=2), ""]
        if top in self._in_src:
            is_named = bool(name) and top not in sys.stdlib_module_names and gives(self._sources, top, [name])
            return f"{SRC_DIR}.{path}" if is_setting or is_named else path
        is_other = top == SRC_DIR and name in self._names and f"{SRC_DIR}.{name}" not in self._modules
        return path.removeprefix(f"{SRC_DIR}.") if is_other else path
