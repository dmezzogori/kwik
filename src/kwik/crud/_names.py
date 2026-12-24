"""
How the name of a role or a permission, and the email of a user, are written and looked up.

The schemas write and show a name in lower case and without spaces around it, so the row that was created from
``" Editor "`` has the name ``editor``. In an email they write the domain in lower case. A database can also hold a name
or an email that did not come through the schemas and is written in another way.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from pydantic import EmailStr, TypeAdapter, ValidationError

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

__all__ = ["ExactName", "by_each_spelling", "email_spelling", "exact_names", "schema_spelling"]

_EMAIL: Final[TypeAdapter[str]] = TypeAdapter(EmailStr)


class ExactName(str):
    """
    The name of a permission that no other one stands for in `crud_users.has_permissions`.

    `exact_names` makes them. A class that replaces the method gets a string that stays an exact name when it hands it
    on to the original, also through `str`.
    """

    __slots__ = ()

    def __str__(self) -> str:
        """Return the name itself, which goes on being exact."""
        return self


def schema_spelling(name: str) -> str:
    """Return a name as the schemas write and show it."""
    return name.strip().lower()


def exact_names(names: Iterable[str]) -> list[str]:
    """
    Return the names in order, each so that it means only the permission with exactly this name.

    One that the schemas write in the same way means no other anyway. It stays what it is, such as a member of an enum.
    """
    return [name if schema_spelling(name) == name else ExactName(str.__str__(name)) for name in sorted(names)]


def email_spelling(email: str) -> str:
    """Return an email as the schemas write it, or as it is when they refuse it."""
    try:
        return _EMAIL.validate_python(email)
    except ValidationError:
        return email


def by_each_spelling(
    filters: dict[str, str], field: str = "name", spelling: Callable[[str], str] = schema_spelling
) -> list[dict[str, str]]:
    """
    Return `filters` with the `field` as it was given, and then as the schemas write it when that differs.

    A value that is no string, such as the None of an optional value, has no other spelling, and finds nothing.
    """
    given = filters.get(field)
    if not isinstance(given, str):
        return [filters]
    return [{**filters, field: value} for value in dict.fromkeys((given, spelling(given)))]
