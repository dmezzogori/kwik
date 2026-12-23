"""The error for a name that kwik 2.0 removed: it names what to use instead and links to the migration guide."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from typing import NoReturn

_MIGRATION_GUIDE = "https://davide.mezzogori.com/kwik/migration-2.0/#removed-names"


def removed_names(module: str, replacements: Mapping[str, str | None]) -> Callable[[str], NoReturn]:
    """
    Return the `__getattr__` of a module that had other names in kwik 1.x.

    `replacements` maps each removed name to the path of what replaces it, or to None. Any other name is missing as in
    every module: pytest, `inspect` and `mock` ask modules for names that they do not have. A module assigns the result
    under `if not TYPE_CHECKING`, since a type checker takes a module with a `__getattr__` for one that has every name.
    """

    def missing_name(name: str) -> NoReturn:
        if name not in replacements:
            msg = f"module {module!r} has no attribute {name!r}"
            raise AttributeError(msg)
        replacement = replacements[name]
        use = f", use {replacement}" if replacement else ""
        msg = f"{name} was removed in kwik 2.0{use}; see the migration guide: {_MIGRATION_GUIDE}"
        raise ImportError(msg)

    return missing_name
