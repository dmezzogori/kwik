"""
What the settings and the root of a project say that its code does not have.

With a slip in a name, code that was to stay is converted. With a root above the directory that Python imports from,
nothing follows the imports of the project, and their calls get no ``await``.
"""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

from kwik_migrate.convert.config import FUNCTION_KEYS, matches
from kwik_migrate.convert.runners import find_runner
from kwik_migrate.convert.scopes import Imported
from kwik_migrate.index import SRC_DIR

if TYPE_CHECKING:
    from pathlib import Path

    from kwik_migrate.convert.config import Config
    from kwik_migrate.convert.symbols import SymbolIndex


FUNCTION = "module or function (as `app.tools` or `app.export:main`)"
KINDS = {"stores": "class (as `app.auth.Store`)", "runner": "variable (as `app.jobs:runner`)"}
"""What the name in a setting has to be, and its form; a ``FUNCTION`` for those of ``FUNCTION_KEYS``."""


def unmatched(config: Config, symbols: SymbolIndex) -> tuple[str, ...]:
    """
    Return a sentence for each name of the settings that nothing in the project has.

    A name that is there and has no effect counts too: the one of an import or an alias, or of a file that is left out.
    """
    names = [*symbols.index.modules, *symbols.functions]
    found = [
        (key, entry)
        for key in FUNCTION_KEYS
        for entry in getattr(config, key)
        if not any(matches([entry], name) for name in names)
    ]
    found += [("stores", name) for name in config.stores if name not in symbols.classes]
    if config.runner is not None and find_runner(config.runner, symbols) is None:
        found.append(("runner", config.runner))
    return tuple(
        f"{key}: {name!r} names no {KINDS.get(key, FUNCTION)} that the tool reads there;"
        " give the place where it is defined"
        for key, name in found
    )


def other_roots(symbols: SymbolIndex) -> tuple[str, ...]:
    """
    Return a sentence for each directory from which code imports what the index has under a longer name.

    That is the one to give as ``ROOT``, or a directory of scripts that import each other. What a library may have is
    left out: a module counts for a name that it defines, or that of a module in it.
    """
    modules = symbols.index.modules
    found: dict[Path, str] = {}
    for path, name in sorted(_imported(symbols)):
        for module in modules.keys() - symbols.test_modules:
            if name and module.endswith(f".{path}.{name}"):
                imported = f"{path}.{name}"
            elif module.endswith(f".{path}") and (not name or _defines(symbols, module, name)):
                imported = path
            else:
                continue
            file = modules[module].path
            place = file.parent if file.name == "__init__.py" else file
            directory = place.parents[imported.count(".")]
            directory = directory.parent if directory.name == SRC_DIR else directory
            text = f"`{imported}` is imported from `{{0}}`, and is `{module}` for the tool, which does not follow such "
            found.setdefault(
                directory, f"{text}imports: give the directory `{{0}}` as ROOT, or await their calls by hand"
            )
    root = symbols.index.root
    named = {place.relative_to(root).as_posix(): text for place, text in found.items() if root and place != root}
    return tuple(named[place].format(place) for place in sorted(named))


def _imported(symbols: SymbolIndex) -> set[tuple[str, str]]:
    """Return what imports name that is not known, each module with the name taken from it, empty for a plain one."""
    top_scopes = symbols.module_scopes.values()
    scopes = [*top_scopes, *(info.scope for info in symbols.owners.values())]
    bindings = (one for scope in scopes for several in scope.bindings.values() for one in several)
    taken = {(one.path, one.name) for one in bindings if isinstance(one, Imported) and one.path and one.name}
    loaded = {f"{path}." for path, _ in taken}
    plain = {path for scope in top_scopes for path in scope.loaded if "." in path}
    taken |= {(path, "") for path in plain if not any(one.startswith(f"{path}.") for one in loaded)}
    known = {name.partition(".")[0] for name in symbols.index.modules} | sys.stdlib_module_names
    return {(path, name) for path, name in taken if path.partition(".")[0] not in known}


def _defines(symbols: SymbolIndex, module: str, name: str) -> bool:
    """Tell whether a module gives a name its value, and does not import it, as the client of a library."""
    return any(not isinstance(one, Imported) for one in symbols.module_scopes[module].bindings.get(name, ()))
