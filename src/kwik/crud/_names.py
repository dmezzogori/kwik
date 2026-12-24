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
    from collections.abc import Callable

__all__ = ["ExactName", "by_each_spelling", "email_spelling", "schema_spelling"]

_EMAIL: Final[TypeAdapter[str]] = TypeAdapter(EmailStr)


class ExactName(str):
    """
    The name of a permission that no other one stands for in `crud_users.has_permissions`.

    A class that replaces the method gets an ordinary string, and hands it on as it is when it calls the original.
    """

    __slots__ = ()

    @classmethod
    def of(cls, name: str) -> ExactName:
        """Return `name`, which may be the member of an enum, as an exact name."""
        return cls(str.__str__(name))


def schema_spelling(name: str) -> str:
    """Return a name as the schemas write and show it."""
    return name.strip().lower()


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
