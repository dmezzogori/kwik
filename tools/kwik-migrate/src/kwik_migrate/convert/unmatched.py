"""The names in the configuration that nothing in the project has: with a slip, code that was to stay is converted."""

from __future__ import annotations

from typing import TYPE_CHECKING

from kwik_migrate.convert.config import FUNCTION_KEYS, matches
from kwik_migrate.convert.runners import find_runner

if TYPE_CHECKING:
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
