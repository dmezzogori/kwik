"""
How the name of a role or a permission is looked up.

Their schemas write a name in lower case and without spaces around it, so the row that was created from ``" Editor "``
has the name ``editor``. A database can also hold a name that did not come through the schemas and has capitals.
"""

from __future__ import annotations

__all__ = ["by_each_spelling"]


def by_each_spelling(filters: dict[str, str]) -> list[dict[str, str]]:
    """Return `filters` with the ``name`` as it was given, and then as the schemas write it when that differs."""
    if "name" not in filters:
        return [filters]
    given = filters["name"]
    return [{**filters, "name": name} for name in dict.fromkeys((given, given.strip().lower()))]
