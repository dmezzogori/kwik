"""What ``from library import *`` gives, for the libraries of which that is known."""

from __future__ import annotations

import importlib
import tomllib
from functools import cache
from pathlib import Path

PACKAGED_NAMES = Path(__file__).resolve().parents[1] / "data" / "star_names.toml"
STANDARD = frozenset(
    {
        *("collections", "collections.abc", "contextlib", "dataclasses", "datetime", "decimal", "enum", "functools"),
        *("itertools", "json", "logging", "math", "os", "os.path", "pathlib", "re", "string", "time", "typing", "uuid"),
    }
)
"""The modules of Python that are imported to see their names; the import of another one might do something."""


@cache
def _packaged() -> dict[str, frozenset[str]]:
    table = tomllib.loads(PACKAGED_NAMES.read_text(encoding="utf-8"))
    return {module: frozenset(names.split()) for module, names in table.items()}


@cache
def names_given_by(module: str) -> frozenset[str] | None:
    """Return the names that a star import of a library gives, None when that is not known."""
    if module not in STANDARD:
        return _packaged().get(module)
    found = vars(importlib.import_module(module))
    return frozenset(found.get("__all__") or (name for name in found if not name.startswith("_")))
