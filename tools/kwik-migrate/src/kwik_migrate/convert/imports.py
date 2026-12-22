"""Where the bare imports of a test lead: pytest puts the directory of each test and conftest on the path."""

from __future__ import annotations

import sys
from pathlib import PurePath
from typing import TYPE_CHECKING

from kwik_migrate.index import SRC_DIR

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Iterator

CONFTEST = "conftest"


def is_test_module(module: str, *, or_conftest: bool = False) -> bool:
    """Tell whether pytest collects a module by its name, or loads it as a conftest."""
    last = module.rpartition(".")[2]
    return last.startswith("test_") or last.endswith("_test") or (or_conftest and last == CONFTEST)


class ImportRoots:
    """
    The directories, by their dotted names, that pytest puts on the path in its default import mode.

    For a test or conftest, that is the first directory upwards that is no package. ``from base import X`` then means
    the file ``base.py`` in it, which the index knows by its place below the root of the project. Only the directories
    in the path of the tests count: a module elsewhere may have the name of a test without being one.
    """

    def __init__(self, modules: Collection[str], tests_path: str) -> None:
        """Find the directories for the modules of an index; a package is there under its own name."""
        self._modules = modules
        self._names = {name.partition(".")[0] for name in modules}
        parts = PurePath(tests_path).parts
        tests = ".".join(parts[1:] if len(parts) > 1 and parts[0] == SRC_DIR else parts)
        inside = [name for name in modules if not tests or f"{name}.".startswith(f"{tests}.")]
        self._own = {self._root_of(name) for name in inside if is_test_module(name, or_conftest=True)} - {""}
        self._with_conftest = {self._root_of(name) for name in inside if name.rpartition(".")[2] == CONFTEST}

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

    def prefix(self, module: str, path: str, names: Iterable[str] = ()) -> str:
        """
        Return what to put before ``path``, or before its first name, to get its name in the index; mostly nothing.

        ``names`` are those that ``from path import ...`` takes from it. A directory without a module of that name is
        not enough: Python prefers an installed package to it. The standard library is never hidden.
        """
        top = path.partition(".")[0]
        if top in self._names or top in sys.stdlib_module_names:
            return ""
        for directory in self._visible_from(module):
            found = f"{directory}.{path}"
            if found in self._modules or any(f"{found}.{name}" in self._modules for name in names):
                return f"{directory}."
        return ""
