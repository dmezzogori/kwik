"""
How the name of a role or a permission is written and looked up.

Their schemas write and show a name in lower case and without spaces around it, so the row that was created from
``" Editor "`` has the name ``editor``. A database can also hold a name that did not come through the schemas and has
capitals.
"""

from __future__ import annotations

__all__ = ["by_each_spelling", "schema_spelling"]


def schema_spelling(name: str) -> str:
    """Return a name as the schemas write and show it."""
    return name.strip().lower()


def by_each_spelling(filters: dict[str, str]) -> list[dict[str, str]]:
    """
    Return `filters` with the ``name`` as it was given, and then as the schemas write it when that differs.

    A name that is no string, such as the None of an optional value, has no other spelling, and finds nothing.
    """
    given = filters.get("name")
    if not isinstance(given, str):
        return [filters]
    return [{**filters, "name": name} for name in dict.fromkeys((given, schema_spelling(given)))]
