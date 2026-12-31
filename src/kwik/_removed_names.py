"""The error for a name that kwik 2.0 or 3.0 removed: it names what to use instead and links to the guide."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from typing import NoReturn

MIGRATION_GUIDE = "https://davide.mezzogori.com/kwik/migration-2.0/"
MIGRATION_GUIDE_3_0 = "https://davide.mezzogori.com/kwik/migration-3.0/"


def removed_names(
    module: str,
    replacements: Mapping[str, str | None] | None = None,
    *,
    in_3_0: Mapping[str, str | None] | None = None,
) -> Callable[[str], NoReturn]:
    """
    Return the `__getattr__` of a module that had other names in an earlier major version of kwik.

    `replacements` maps each name that 2.0 removed, and `in_3_0` each one that 3.0 removed, to the path of what
    replaces it, or to None. Any other name is missing as in every module: pytest, `inspect` and `mock` ask modules for
    names that they do not have. A module assigns the result under `if not TYPE_CHECKING`, since a type checker takes a
    module with a `__getattr__` for one that has every name.
    """

    def missing_name(name: str) -> NoReturn:
        if in_3_0 is not None and name in in_3_0:
            version, guide, replacement = "3.0", MIGRATION_GUIDE_3_0, in_3_0[name]
        elif replacements is not None and name in replacements:
            version, guide, replacement = "2.0", MIGRATION_GUIDE, replacements[name]
        else:
            msg = f"module {module!r} has no attribute {name!r}"
            raise AttributeError(msg)
        use = f", use {replacement}" if replacement else ""
        msg = f"{name} was removed in kwik {version}{use}; see the migration guide: {guide}#removed-names"
        raise ImportError(msg)

    return missing_name
